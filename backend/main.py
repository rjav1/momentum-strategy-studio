import yfinance as yf
from fastapi import FastAPI, HTTPException, Query, UploadFile, File, WebSocket, WebSocketDisconnect
from fastapi.responses import StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import List, Dict, Any, Optional, Union
import json
from datetime import datetime, timedelta
import time
import pandas as pd
import numpy as np
import os
import io
import base64
import matplotlib
matplotlib.use('Agg')  # Use non-interactive backend
import matplotlib.pyplot as plt
import mplfinance as mpf
import warnings
warnings.filterwarnings('ignore')
import concurrent.futures
import requests
import asyncio
from pathlib import Path
from logging_manager import logging_manager, log_info, log_warn, log_error, log_debug

# Global cache for all NYSE tickers
nyse_ticker_cache = None
nyse_ticker_cache_time = 0
NYSE_TICKER_CACHE_DURATION = 60 * 60 * 12  # 12 hours

# Global cache for sector performance data
sector_performance_cache = {}
SECTOR_CACHE_DURATION = 60 * 60 * 2  # 2 hours


app = FastAPI(title="Advanced Momentum Trading Strategy API", version="2.1.0")

# Add CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# In-memory cache
cache = {}
CACHE_DURATION = 300  # 5 minutes for data caching

# In-memory storage for strategies and data
strategies = {}
uploaded_data = {}
backtest_results = {}

# Load built-in strategies
def load_builtin_strategies():
    """Load built-in strategies"""
    try:
        # Import the breakout strategy
        from strategies.breakout_strategy import get_strategy_info
        
        strategy_info = get_strategy_info()
        strategy_id = "breakout_strategy"
        
        strategies[strategy_id] = {
            'id': strategy_id,
            'name': 'Breakout Strategy',
            'type': 'builtin',
            'description': strategy_info['metadata']['description'],
            'timeframe': strategy_info['metadata']['timeframe'],
            'config': strategy_info['config'],
            'loaded_at': datetime.now().isoformat()
        }
        
        print(f"Loaded built-in strategy: {strategy_info['metadata']['name']}")
        
    except Exception as e:
        print(f"Error loading built-in strategies: {e}")

# Load built-in strategies on startup
load_builtin_strategies()

class TickerData(BaseModel):
    symbol: str
    name: str
    current_price: float
    daily_change: float
    daily_change_percent: float
    timestamps: List[str]
    prices: List[float]
    highs: List[float]
    lows: List[float]
    opens: List[float]
    volumes: List[int]

class BacktestRequest(BaseModel):
    ticker: str
    period: str = "1y"
    initial_capital: float = 10000.0

class StrategyMetadata(BaseModel):
    name: str
    type: str  # "single_asset" or "screened_multi"
    description: Optional[str] = None

class BacktestConfig(BaseModel):
    strategy_id: str
    data_id: str
    screener_id: Optional[str] = None
    initial_capital: float = 100000
    commission: float = 0.001
    slippage: float = 0.0005

class BacktestResult(BaseModel):
    id: str
    strategy_name: str
    dataset_name: str
    performance: float
    sharpe_ratio: float
    max_drawdown: float
    total_trades: int
    win_rate: float
    equity_curve: List[float]
    trade_log: List[Dict]

class ScreenResult(BaseModel):
    symbol: str
    criteria_met: Dict[str, bool]   # Map of criterion name to whether it was met
    total_met: int                  # Total number of criteria met
    pattern_strength: str           # "Strong" / "Moderate" / "Weak"
    confidence_score: float         # Confidence percentage (0-100)
    name: Optional[str] = None      # Company name (optional, for backward compatibility)

class MomentumCriteria(BaseModel):
    # Criterion 1: Large percentage move
    days_large_move: int            # lookback window (e.g. 30)
    pct_large_move: float           # e.g. 0.30 for 30%

    # Criteria 2 & 3: Consolidation pattern  
    min_consol_days: int            # minimum days of tight range (e.g. 3)
    max_consol_days: int            # maximum days of tight range (e.g. 20)
    max_range_pct: float            # max (high–low)/open per bar during consolidation
    below_avg_volume: bool          # require volume < rolling mean vol
    below_avg_range: bool           # require range < rolling mean range

    # Criterion 4: MA10 tolerance
    ma10_tolerance_pct: float       # e.g. 0.04 for ±4%

    # Criterion 7: Reconsolidation after breakout
    reconsol_days: int              # days to re‑test tight range after initial breakout
    reconsol_volume_pct: float      # require volume during reconsol < prior period avg

    # Criterion 8 & 9: Technical analysis
    linear_r2_threshold: float      # e.g. 0.9 for R² of price vs time
    avoid_barcode_max_avgrange: float  # max average range pct to avoid barcode patterns

class MomentumAnalysisResult(BaseModel):
    symbol: str
    pattern_found: bool
    confidence_score: float
    analysis_report: Optional[str] = None
    chart_image_base64: Optional[str] = None
    criteria_details: Optional[MomentumCriteria] = None
    total_criteria_met: int
    pattern_strength: str  # "Strong", "Moderate", "Weak"
    criteria_met: Optional[Dict[str, bool]] = None
    move_boundaries: Optional[Dict[str, Any]] = None  # Start and end candle indices for chart indicators

# --- Utility Functions for New Momentum Screening ---

def fetch_ohlcv(symbol: str, days: int) -> pd.DataFrame:
    """Fetch OHLCV data for a symbol with additional calculated fields."""
    try:
        ticker = yf.Ticker(symbol)
        # Get extra days to ensure we have enough data for moving averages
        df = ticker.history(period=f"{days + 20}d")
        if df.empty or len(df) < days:
            raise ValueError(f"Insufficient data for {symbol}")
        
        # Take only the required number of days
        df = df.tail(days).copy()
        
        # Calculate range percentage: (High - Low) / Open
        df["range_pct"] = (df["High"] - df["Low"]) / df["Open"]
        df["range_pct"] = df["range_pct"].fillna(0)
        
        return df
    except Exception as e:
        raise ValueError(f"Error fetching data for {symbol}: {str(e)}")

def check_large_move(df: pd.DataFrame, pct_threshold: float) -> bool:
    """Criterion 1: Check if total percentage move from start to end meets threshold."""
    if len(df) < 2:
        return False
    
    start_price = df["Close"].iloc[0]
    end_price = df["Close"].iloc[-1]
    
    if start_price <= 0:
        return False
        
    total_move_pct = (end_price - start_price) / start_price
    return total_move_pct >= pct_threshold

def find_consolidation_pattern(df: pd.DataFrame, min_days: int, max_days: int, 
                              max_range_pct: float, below_avg_volume: bool, 
                              below_avg_range: bool) -> bool:
    """
    Criteria 2 & 3: Find consolidation pattern with emphasis on:
    - Drop in volume 
    - Lower ADR (Average Daily Range) percentage between 3-20%
    - Stability with candles having closer open/closing ranges
    """
    if len(df) < max_days:
        return False
    
    # Calculate rolling averages for volume and range
    vol_window = min(50, len(df) // 2)  # Use 50-day window for rolling averages
    range_window = min(10, len(df) // 2)
    
    df_rolling = df.copy()
    df_rolling["vol_sma"] = df_rolling["Volume"].rolling(window=vol_window, min_periods=1).mean()
    df_rolling["range_sma"] = df_rolling["range_pct"].rolling(window=range_window, min_periods=1).mean()
    
    # Look for consolidation patterns of different lengths
    for length in range(min_days, max_days + 1):
        if len(df_rolling) < length:
            continue
            
        # Get the most recent 'length' bars for consolidation analysis
        consolidation_segment = df_rolling.tail(length)
        
        # Check if all bars in this segment have acceptable range
        if consolidation_segment["range_pct"].max() > max_range_pct:
            continue
        
        # Check volume requirement: volume should be below average during consolidation
        if below_avg_volume:
            vol_sma_segment = consolidation_segment["vol_sma"]
            if (consolidation_segment["Volume"] > vol_sma_segment).any():
                continue
        
        # Check range requirement: ranges should be below average during consolidation  
        if below_avg_range:
            range_sma_segment = consolidation_segment["range_sma"]
            if (consolidation_segment["range_pct"] > range_sma_segment).any():
                continue
        
        # Additional check: ensure stability with closer open/closing ranges
        # Calculate average body size (abs(close - open) / open) during consolidation
        body_sizes = abs(consolidation_segment["Close"] - consolidation_segment["Open"]) / consolidation_segment["Open"]
        avg_body_size = body_sizes.mean()
        
        # Consolidation should have smaller body sizes (closer open/close)
        if avg_body_size <= max_range_pct * 0.5:  # Body size should be smaller than range
            return True
    
    return False

def check_ma10_tolerance(df: pd.DataFrame, tolerance_pct: float) -> bool:
    """Criterion 4: Check if last close is within tolerance of 10-day moving average."""
    if len(df) < 10:
        return False
    
    ma10 = df["Close"].rolling(window=10).mean().iloc[-1]
    last_close = df["Close"].iloc[-1]
    
    if pd.isna(ma10) or ma10 <= 0:
        return False
    
    deviation_pct = abs(last_close - ma10) / ma10
    return deviation_pct <= tolerance_pct

def check_reconsolidation(df: pd.DataFrame, reconsol_days: int, volume_pct_threshold: float) -> bool:
    """
    Criterion 7: Check reconsolidation after breakout.
    After initial breakout, following reconsol_days should have volume ≤ breakout volume × volume_pct_threshold
    """
    if len(df) < reconsol_days + 2:  # Need at least breakout day + reconsol days
        return False
    
    # Identify the breakout day (day before the reconsolidation period)
    breakout_day_idx = -(reconsol_days + 1)
    breakout_volume = df["Volume"].iloc[breakout_day_idx]
    
    # Check volume during reconsolidation period (last reconsol_days bars)
    reconsol_segment = df.tail(reconsol_days)
    volume_threshold = breakout_volume * volume_pct_threshold
    
    # All reconsolidation days should have volume below threshold
    return (reconsol_segment["Volume"] <= volume_threshold).all()

def compute_linear_r2(df: pd.DataFrame) -> float:
    """Criterion 8: Compute R² of closing price vs time to measure linearity."""
    if len(df) < 3:
        return 0.0
    
    y = df["Close"].values
    x = np.arange(len(y))
    
    try:
        # Fit linear regression: y = ax + b
        coeffs = np.polyfit(x, y, 1)
        y_pred = np.polyval(coeffs, x)
        
        # Calculate R²
        ss_res = np.sum((y - y_pred) ** 2)  # Sum of squares of residuals
        ss_tot = np.sum((y - np.mean(y)) ** 2)  # Total sum of squares
        
        if ss_tot == 0:
            return 1.0 if ss_res == 0 else 0.0
        
        r_squared = 1 - (ss_res / ss_tot)
        return max(0.0, r_squared)  # Ensure non-negative
        
    except Exception:
        return 0.0

def check_avoid_barcode_pattern(df: pd.DataFrame, max_avg_range: float) -> bool:
    """
    Criterion 9: Check if average range percentage is below threshold to avoid barcode patterns.
    Barcode patterns have erratic, high-frequency price movements.
    """
    if len(df) == 0:
        return False
    
    avg_range_pct = df["range_pct"].mean()
    return avg_range_pct <= max_avg_range

def get_comprehensive_stock_list() -> list:
    """
    Load the trading universe (NASDAQ/NYSE tickers) from backend/data/universe.csv.
    Kept as a thin wrapper around services.universe for backward compatibility
    with call sites that still import this symbol from main.
    """
    from services.universe import get_comprehensive_stock_list as _load_universe
    return _load_universe()


def calculate_moving_averages(df: pd.DataFrame) -> pd.DataFrame:
    """Calculate multiple moving averages for trend analysis."""
    df = df.copy()
    df['SMA10'] = df['Close'].rolling(window=10).mean()
    df['SMA20'] = df['Close'].rolling(window=20).mean()
    df['SMA50'] = df['Close'].rolling(window=50).mean()
    df['SMA200'] = df['Close'].rolling(window=200).mean()
    return df

def calculate_atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """Calculate Average True Range for volatility analysis."""
    high_low = df['High'] - df['Low']
    high_close = np.abs(df['High'] - df['Close'].shift())
    low_close = np.abs(df['Low'] - df['Close'].shift())
    ranges = pd.concat([high_low, high_close, low_close], axis=1)
    true_range = ranges.max(axis=1)
    return true_range.rolling(window=period).mean()

def detect_momentum_move_boundaries(df: pd.DataFrame) -> tuple[int, int, float, dict]:
    """
    Enhanced momentum move detection that prioritizes recent consolidation breakouts.
    
    Key improvements:
    1. Find consolidation periods first
    2. Look for breakouts from consolidation 
    3. Strong recency bias (10x preference for recent moves)
    4. Require volume confirmation during momentum phase
    
    Returns:
        tuple: (start_candle_index, end_candle_index, total_move_pct, move_details)
    """
    if len(df) < 30:
        return -1, -1, 0.0, {}
    
    # Calculate additional metrics for move detection
    df['price_change_pct'] = df['Close'].pct_change() * 100
    df['volume_ratio'] = df['Volume'] / df['volume_sma']
    df['price_vs_sma10'] = ((df['Close'] - df['SMA10']) / df['SMA10']) * 100
    
    # Calculate momentum indicators
    df['momentum_5'] = df['Close'].pct_change(5) * 100  # 5-day momentum
    df['momentum_10'] = df['Close'].pct_change(10) * 100  # 10-day momentum
    df['volume_momentum'] = df['Volume'].pct_change(5) * 100  # Volume momentum
    
    # Get current ADR for threshold calculation
    current_adr = df['ADR_20'].iloc[-1] if not pd.isna(df['ADR_20'].iloc[-1]) else 5.0
    required_move = current_adr * 3  # Need 3x ADR
    
    # Look for the most recent significant move in the last 45 days (reduced from 60)
    lookback_days = min(45, len(df))
    recent_data = df.tail(lookback_days).copy()
    
    best_move = 0.0
    best_start = -1
    best_end = -1
    best_score = 0.0
    
    # STEP 1: Find consolidation periods first, then look for breakouts
    # RECENCY REQUIREMENT: Only moves within last 25 days (no old moves!)
    max_days_old = 25
    earliest_start = max(10, len(recent_data) - max_days_old)
    
    for potential_start in range(len(recent_data) - 5, earliest_start, -1):
        if potential_start < 10:  # Need at least 10 days of prior data for consolidation analysis
            continue
            
        # STEP 2: Check for consolidation period BEFORE this potential start
        lookback_period = min(10, potential_start)  # Look back up to 10 days for consolidation
        if lookback_period < 5:
            continue
            
        consol_start = potential_start - lookback_period
        consol_data = recent_data.iloc[consol_start:potential_start]
        
        # Consolidation criteria (must be tight, low volume, low momentum)
        consol_range = (consol_data['High'].max() - consol_data['Low'].min()) / consol_data['Open'].mean() * 100
        consol_volume_avg = consol_data['volume_ratio'].mean()
        consol_momentum_avg = consol_data['momentum_5'].abs().mean()
        consol_momentum_std = consol_data['momentum_5'].std()
        
        # RELAXED consolidation requirements for better recent move detection
        # Make requirements more lenient for recent moves to avoid missing good patterns
        is_valid_consolidation = (
            consol_range < current_adr * 5.0 and  # More relaxed range (5.0x ADR - allows more movement)
            consol_volume_avg < 1.5 and  # More relaxed volume requirement  
            consol_momentum_avg < current_adr * 3.0 and  # Allow more momentum during consolidation
            consol_momentum_std < current_adr * 2.5  # Allow more volatility
        )
        
        # RELAXED: Allow moves even without perfect consolidation 
        # Give preference to moves with consolidation, but don't eliminate others
        consolidation_quality_bonus = 3.0 if is_valid_consolidation else 1.0
            
        # STEP 3: Look for breakout from this consolidation
        # Check multiple potential end points for the momentum move
        for potential_end in range(potential_start + 3, min(potential_start + 10, len(recent_data))):
            start_price = recent_data.iloc[potential_start]['Low']  # Breakout start
            end_price = recent_data.iloc[potential_end]['High']     # Momentum high
            
            if start_price <= 0:
                continue
                
            move_pct = ((end_price - start_price) / start_price) * 100
            move_duration = potential_end - potential_start + 1
            
            # ENHANCED: Sharp move requirements - quick and intense only
            if move_pct < required_move or move_duration > 6:  # Maximum 6 days for sharp moves
                continue
                
            # Calculate move velocity (% per day) - must be sharp and fast
            move_velocity = move_pct / move_duration
            min_velocity = current_adr * 0.6  # Need at least 0.6x ADR per day for sharpness (relaxed)
            if move_velocity < min_velocity:
                continue
                
            # STEP 4: Analyze the momentum move quality
            move_data = recent_data.iloc[potential_start:potential_end+1]
            
            # SHARP MOVE QUALITY ANALYSIS - strict requirements for momentum bursts
            up_days = sum(1 for i in range(len(move_data)) 
                         if move_data.iloc[i]['price_change_pct'] > 0)
            up_ratio = up_days / len(move_data) if len(move_data) > 0 else 0
            
            # VOLUME SURGE REQUIREMENT - must have strong volume during momentum
            avg_volume_ratio = move_data['volume_ratio'].mean()
            max_volume_ratio = move_data['volume_ratio'].max()
            volume_surge = max_volume_ratio  # Peak volume during move
            
            # REQUIRE significant volume surge for sharp moves  
            if avg_volume_ratio < 1.2 or volume_surge < 1.8:  # Need both avg volume AND a surge (slightly relaxed)
                continue
                
            # MOMENTUM CONSISTENCY - most days must show strong momentum  
            strong_momentum_days = sum(1 for i in range(len(move_data)) 
                                     if move_data.iloc[i]['momentum_5'] > current_adr)
            momentum_consistency = strong_momentum_days / len(move_data)
            
            # Require high momentum consistency for sharp moves
            if momentum_consistency < 0.6:  # 60% of days must have strong momentum
                continue
                
            # *** CRITICAL: CHECK FOR POST-MOVE CONSOLIDATION ***
            # True momentum moves should be followed by consolidation/digestion
            post_move_consolidation_bonus = 1.0
            
            # Check if there's sufficient data after the move for consolidation analysis
            post_move_days_available = len(recent_data) - potential_end - 1
            if post_move_days_available >= 5:  # Need at least 5 days after move
                # Analyze the 5-10 days AFTER the momentum move
                post_move_end = min(potential_end + 10, len(recent_data) - 1)
                post_move_start = potential_end + 1
                
                if post_move_end > post_move_start:
                    post_move_data = recent_data.iloc[post_move_start:post_move_end+1]
                    
                    # Check for consolidation characteristics AFTER the move
                    post_range = (post_move_data['High'].max() - post_move_data['Low'].min()) / post_move_data['Close'].iloc[0] * 100
                    post_volume_avg = post_move_data['volume_ratio'].mean()
                    post_momentum_avg = post_move_data['momentum_5'].abs().mean()
                    
                    # Good post-move consolidation: tight range, lower volume, less momentum
                    has_post_consolidation = (
                        post_range < current_adr * 3.0 and  # Tight range after move
                        post_volume_avg < avg_volume_ratio * 0.8 and  # Volume cooling off
                        post_momentum_avg < current_adr * 1.5  # Less momentum (digestion)
                    )
                    
                    if has_post_consolidation:
                        post_move_consolidation_bonus = 3.0  # HUGE bonus for proper post-move consolidation
                    else:
                        # No proper consolidation after - significant penalty
                        post_move_consolidation_bonus = 0.3
            else:
                # Move too recent to check post-consolidation - neutral score
                post_move_consolidation_bonus = 1.0
                
            # Calculate quality scores for final scoring
            volume_score = min(avg_volume_ratio / 1.5, 3.0)  # Allow higher volume scores
            momentum_ratio = momentum_consistency
            
            # 4. Use the consolidation quality bonus calculated above
            consolidation_bonus = consolidation_quality_bonus
            
            # 5. MODEST recency bias - allow move strength to dominate
            days_from_end = len(recent_data) - potential_end
            # Gentle recency preference that doesn't override move quality
            if days_from_end <= 7:
                recency_bonus = 2.5   # Modest bonus for recent moves (last week)
            elif days_from_end <= 14:
                recency_bonus = 2.0   # Small bonus for somewhat recent (last 2 weeks)
            elif days_from_end <= 21:
                recency_bonus = 1.5   # Tiny bonus for moderately recent (last 3 weeks)
            else:
                recency_bonus = 1.0   # Base score for older moves
            
            # 6. VELOCITY-BASED SCORING - prioritize sharp, fast moves with volume surges
            velocity_score = move_velocity * 10.0  # 10x weight for velocity (% per day)
            volume_surge_score = volume_surge * 5.0  # 5x weight for volume surge
            move_strength_score = move_pct * 3.0  # 3x weight for total move size
            quality_score = (up_ratio * 0.3 + momentum_ratio * 0.7) * 20  # Favor momentum consistency
            
            # Sharp moves get massive bonuses
            velocity_bonus = 1.0
            if move_velocity > current_adr * 1.5:  # Very sharp moves (>1.5x ADR per day)
                velocity_bonus = 3.0
            elif move_velocity > current_adr * 1.0:  # Sharp moves (>1x ADR per day)  
                velocity_bonus = 2.0
                
            # Duration penalty for longer moves
            duration_penalty = 1.0
            if move_duration <= 3:
                duration_penalty = 2.0  # Bonus for very quick moves
            elif move_duration <= 5:
                duration_penalty = 1.5  # Bonus for quick moves
            
            final_score = (velocity_score + volume_surge_score + move_strength_score + quality_score) * consolidation_bonus * recency_bonus * velocity_bonus * duration_penalty * post_move_consolidation_bonus
            
            if final_score > best_score:
                best_score = final_score
                best_move = move_pct
                best_start = len(df) - lookback_days + potential_start
                best_end = len(df) - lookback_days + potential_end
    
    # The new algorithm already identifies precise boundaries, so no need for complex post-processing
    # Just validate we found a valid move
    if best_start == -1 or best_end == -1:
        return -1, -1, 0.0, {}
    
    # Calculate final move details
    start_price = df.iloc[best_start]['Low']   # Use LOW of start day
    end_price = df.iloc[best_end]['High']      # Use HIGH of end day
    total_move_pct = ((end_price - start_price) / start_price) * 100 if start_price > 0 else 0
    
    # Get volume characteristics
    move_volume_avg = df.iloc[best_start:best_end+1]['volume_ratio'].mean()
    start_volume_ratio = df.iloc[best_start]['volume_ratio']
    end_volume_ratio = df.iloc[best_end]['volume_ratio']
    
    move_details = {
        'start_candle': best_start,
        'end_candle': best_end,
        'start_date': df.index[best_start].strftime('%Y-%m-%d') if hasattr(df.index[best_start], 'strftime') else str(df.index[best_start]),
        'end_date': df.index[best_end].strftime('%Y-%m-%d') if hasattr(df.index[best_end], 'strftime') else str(df.index[best_end]),
        'start_price': round(start_price, 2),
        'end_price': round(end_price, 2),
        'total_move_pct': round(total_move_pct, 2),
        'move_duration': best_end - best_start + 1,
        'start_volume_ratio': round(start_volume_ratio, 2),
        'end_volume_ratio': round(end_volume_ratio, 2),
        'avg_volume_ratio': round(move_volume_avg, 2),
        'required_move': round(required_move, 2),
        'adr_20': round(current_adr, 2),
        'move_score': round(best_score, 2)
    }
    
    return best_start, best_end, total_move_pct, move_details

def calculate_sector_trend_strength(sector_etf: str) -> tuple[float, dict]:
    """
    Calculate Sector/Industry Trend Strength (STS) - a percentile ranking of how often
    the sector ETF outperforms SPY over the past 20 trading days.
    
    Args:
        sector_etf: Sector ETF symbol (e.g., 'XLK', 'XLV')
    
    Returns:
        tuple: (sts_percentile, details_dict)
            - sts_percentile: 0-100 percentile score
            - details_dict: Additional calculation details
    """
    cache_key = f"sts_{sector_etf}_20d"
    current_time = time.time()
    
    # Check cache first
    if cache_key in sector_performance_cache:
        cached_data = sector_performance_cache[cache_key]
        if current_time - cached_data['timestamp'] < SECTOR_CACHE_DURATION:
            return cached_data['sts_score'], cached_data['details']
    
    try:
        # Get 25 days of data to ensure we have at least 20 trading days
        sector_ticker = yf.Ticker(sector_etf)
        sector_data = sector_ticker.history(period="30d", timeout=5)
        
        spy_ticker = yf.Ticker('SPY')
        spy_data = spy_ticker.history(period="30d", timeout=5)
        
        if len(sector_data) < 20 or len(spy_data) < 20:
            return 50.0, {"error": "Insufficient data", "days_available": min(len(sector_data), len(spy_data))}
        
        # Align data to common dates and get last 20 days
        common_dates = sector_data.index.intersection(spy_data.index)
        if len(common_dates) < 20:
            return 50.0, {"error": "Insufficient common dates", "common_days": len(common_dates)}
        
        # Get last 20 trading days
        recent_dates = common_dates[-20:]
        sector_prices = sector_data.loc[recent_dates]['Close']
        spy_prices = spy_data.loc[recent_dates]['Close']
        
        # Calculate daily returns for both
        sector_returns = sector_prices.pct_change().dropna()
        spy_returns = spy_prices.pct_change().dropna()
        
        if len(sector_returns) < 19:  # Need at least 19 daily returns from 20 days
            return 50.0, {"error": "Insufficient return data", "returns_available": len(sector_returns)}
        
        # Calculate daily relative strength (sector return - spy return)
        daily_relative_strength = sector_returns - spy_returns
        
        # Count how many days sector outperformed SPY
        outperforming_days = (daily_relative_strength > 0).sum()
        total_days = len(daily_relative_strength)
        
        # Calculate STS as percentile (0-100)
        sts_percentile = (outperforming_days / total_days) * 100
        
        # Additional details for analysis
        details = {
            "outperforming_days": int(outperforming_days),
            "total_days": int(total_days),
            "avg_daily_outperformance": float(daily_relative_strength.mean() * 100),  # Convert to percentage
            "sector_avg_return": float(sector_returns.mean() * 100),
            "spy_avg_return": float(spy_returns.mean() * 100),
            "calculation_period": "20 trading days"
        }
        
        # Cache the result
        sector_performance_cache[cache_key] = {
            'sts_score': sts_percentile,
            'details': details,
            'timestamp': current_time
        }
        
        return sts_percentile, details
        
    except Exception as e:
        print(f"Error calculating STS for {sector_etf}: {e}")
        return 50.0, {"error": str(e)}


def get_industry_benchmark(stock_symbol: str) -> str:
    """
    Get the appropriate industry/sector ETF benchmark for a given stock.
    
    Args:
        stock_symbol: The stock symbol to analyze
    
    Returns:
        str: Industry ETF symbol, defaults to SPY if industry unknown
    """
    try:
        ticker = yf.Ticker(stock_symbol)
        info = ticker.info
        
        sector = info.get('sector', '').lower()
        industry = info.get('industry', '').lower()
        
        # Mapping of sectors/industries to their corresponding ETFs
        sector_etf_map = {
            # Technology
            'technology': 'XLK',
            'information technology': 'XLK',
            'software': 'XLK',
            'semiconductors': 'SOXX',
            'semiconductor': 'SOXX',
            
            # Healthcare
            'healthcare': 'XLV',
            'health care': 'XLV',
            'biotechnology': 'XBI',
            'pharmaceuticals': 'XPH',
            
            # Financial
            'financial services': 'XLF',
            'financial': 'XLF',
            'banking': 'KBE',
            'insurance': 'KIE',
            'real estate': 'XLRE',
            
            # Energy
            'energy': 'XLE',
            'oil & gas': 'XLE',
            'utilities': 'XLU',
            
            # Consumer
            'consumer discretionary': 'XLY',
            'consumer staples': 'XLP',
            'retail': 'XRT',
            'automotive': 'CARZ',
            
            # Industrial
            'industrials': 'XLI',
            'industrial': 'XLI',
            'aerospace': 'ITA',
            'defense': 'ITA',
            'transportation': 'IYT',
            
            # Materials
            'materials': 'XLB',
            'basic materials': 'XLB',
            'metals & mining': 'XME',
            'gold': 'GDX',
            
            # Communication
            'communication services': 'XLC',
            'communication': 'XLC',
            'telecommunications': 'XLC',
            'media': 'XLC',
            
            # Other specific industries
            'cannabis': 'MJ',
            'gaming': 'ESPO',
            'cloud computing': 'SKYY',
            'cybersecurity': 'HACK',
            'fintech': 'FINX',
            'clean energy': 'ICLN',
            'solar': 'TAN',
            'robotics': 'ROBT',
            'infrastructure': 'IFRA'
        }
        
        # First try to match by specific industry
        for industry_key, etf in sector_etf_map.items():
            if industry_key in industry:
                return etf
        
        # Then try to match by broader sector
        for sector_key, etf in sector_etf_map.items():
            if sector_key in sector:
                return etf
        
        # Default to SPY if no specific industry match found
        return 'SPY'
        
    except Exception as e:
        print(f"Error getting industry benchmark for {stock_symbol}: {e}")
        return 'SPY'

def calculate_relative_strength_vs_industry(df: pd.DataFrame, stock_symbol: str) -> tuple[float, str, str, dict]:
    """
    Calculate Sector/Industry Trend Strength (STS) - a percentile ranking showing how often
    the stock's sector/industry ETF outperforms SPY over the past 20 trading days.
    
    Returns a score where:
    - 0-100 = Percentile ranking
    - 70+ = Strong sector trend strength (threshold for criterion)
    - Example: STS of 70 means sector outperformed SPY on 70% of the past 20 days
    
    Args:
        df: Stock's OHLCV data (used for timeframe reference, not used in STS calc)
        stock_symbol: Stock symbol to determine its industry
    
    Returns:
        tuple: (sts_percentile, sector_etf_used, industry_name, details_dict)
    """
    try:
        # Get the appropriate industry benchmark ETF
        sector_etf = get_industry_benchmark(stock_symbol)
        
        # Get industry/sector information for display
        try:
            ticker = yf.Ticker(stock_symbol)
            info = ticker.info
            industry_name = info.get('industry', info.get('sector', 'Unknown'))
        except:
            industry_name = 'Unknown'
        
        # Calculate Sector/Industry Trend Strength (STS)
        sts_score, sts_details = calculate_sector_trend_strength(sector_etf)
        
        return sts_score, sector_etf, industry_name, sts_details
        
    except Exception as e:
        print(f"Error calculating sector trend strength: {e}")
        return 50.0, 'SPY', 'Unknown', {"error": str(e)}

def check_momentum_pattern(hist_data: pd.DataFrame, stock_symbol: str = None) -> tuple[bool, dict, float]:
    """
    Implement the updated "5 Star Trading Setup/Pattern Checklist" with 9 criteria.
    Returns: (pattern_found, criteria_details, confidence_score)
    """
    if len(hist_data) < 50:  # Need sufficient data for analysis
        return False, {}, 0.0
    
    df = hist_data.copy()
    df['SMA10'] = df['Close'].rolling(window=10).mean()
    df['SMA20'] = df['Close'].rolling(window=20).mean()
    df['SMA50'] = df['Close'].rolling(window=50).mean()
    df['ATR'] = calculate_atr(df)
    
    # Calculate daily ranges and volume metrics
    df['daily_range_pct'] = (df['High'] - df['Low']) / df['Open'] * 100
    df['ADR_20'] = df['daily_range_pct'].rolling(window=20).mean()  # 20-day Average Daily Range
    df['body_size_pct'] = abs(df['Close'] - df['Open']) / df['Open'] * 100
    df['volume_sma'] = df['Volume'].rolling(window=50).mean()
    
    criteria_met = {}
    criteria_details = {}
    
    # Criterion 1: Large percentage move detection (>3 ADR + 0.5% per candle)
    start_candle, end_candle, move_pct, move_details = detect_momentum_move_boundaries(df)
    
    if start_candle != -1 and end_candle != -1:
        # Get current ADR (20-day average daily range)
        current_adr = df['ADR_20'].iloc[-1] if not pd.isna(df['ADR_20'].iloc[-1]) else 5.0  # Default to 5% if no ADR available
        
        # SIMPLIFIED: Use only 3x ADR threshold (removed candle factor per user request)
        # This allows for more sensitive detection of recent momentum moves
        number_of_move_candles = end_candle - start_candle + 1
        base_threshold = current_adr * 3  # Base 3x ADR requirement only
        
        criteria_met['criterion1'] = move_pct > base_threshold
        criteria_details['criterion1'] = {
            'met': criteria_met['criterion1'],
            'move_pct': round(move_pct, 2),
            'adr_20': round(current_adr, 2),
            'base_threshold': round(base_threshold, 2),
            'number_of_move_candles': number_of_move_candles,
            'start_candle': start_candle,
            'end_candle': end_candle,
            'move_details': move_details,
            'description': f"Large move: {move_pct:.1f}% from {move_details['start_date']} to {move_details['end_date']} (need >{base_threshold:.1f}% = 3x ADR of {current_adr:.1f}%)"
        }
    else:
        criteria_met['criterion1'] = False
        criteria_details['criterion1'] = {
            'met': False,
            'move_pct': 0,
            'adr_20': 0,
            'required_move': 0,
            'start_candle': -1,
            'end_candle': -1,
            'move_details': {},
            'description': "No significant momentum move detected"
        }
    
    # Criteria 2 & 3: New consolidation pattern detection using move boundaries
    # Pass the 20-day ADR for correct price stability comparison
    current_adr_20 = df['ADR_20'].iloc[-1] if not pd.isna(df['ADR_20'].iloc[-1]) else 5.0
    consolidation_found, consolidation_details = detect_consolidation_pattern_new(df, start_candle, end_candle, current_adr_20)
    
    criteria_met['criterion2_3'] = consolidation_found
    criteria_details['criterion2_3'] = consolidation_details
    
    # Criterion 4: Most recent close above 50 SMA
    if len(df) >= 50:
        current_price = df['Close'].iloc[-1]
        sma50 = df['SMA50'].iloc[-1]
        
        if not pd.isna(sma50) and sma50 > 0:
            criteria_met['criterion4'] = current_price > sma50
            deviation_pct = ((current_price - sma50) / sma50) * 100
            criteria_details['criterion4'] = {
                'met': criteria_met['criterion4'],
                'current_price': round(current_price, 2),
                'sma50': round(sma50, 2),
                'deviation_pct': round(deviation_pct, 2),
                'description': f"Above 50 SMA: ${current_price:.2f} vs ${sma50:.2f} ({deviation_pct:+.1f}%)"
            }
        else:
            criteria_met['criterion4'] = False
            criteria_details['criterion4'] = {
                'met': False,
                'current_price': round(current_price, 2) if not pd.isna(current_price) else 0,
                'sma50': 0,
                'deviation_pct': 0,
                'description': "50 SMA not available"
            }
    else:
        criteria_met['criterion4'] = False
        criteria_details['criterion4'] = {
            'met': False,
            'current_price': 0,
            'sma50': 0,
            'deviation_pct': 0,
            'description': "Insufficient data for 50 SMA"
        }
    
    # Criterion 5: ADR Range Check (3-20% over last 20 days)
    if len(df) >= 20:
        current_adr = df['ADR_20'].iloc[-1] if not pd.isna(df['ADR_20'].iloc[-1]) else 0
        
        adr_in_range = 3.0 <= current_adr <= 20.0
        criteria_met['criterion5'] = adr_in_range
        criteria_details['criterion5'] = {
            'met': adr_in_range,
            'adr_20': round(current_adr, 2),
            'min_adr': 3.0,
            'max_adr': 20.0,
            'description': f"ADR range: {current_adr:.1f}% (need 3-20%)"
        }
    else:
        criteria_met['criterion5'] = False
        criteria_details['criterion5'] = {
            'met': False,
            'adr_20': 0,
            'min_adr': 3.0,
            'max_adr': 20.0,
            'description': "Insufficient data for ADR calculation"
        }
    
    # Criterion 6: Average Volume >= $1M AND No Volume Anomalies
    if len(df) >= 20:
        # Calculate average volume over recent period (last 20 days) - using ALL data
        recent_volume_data = df.tail(20)
        volume_data = recent_volume_data['Volume']
        price_data = recent_volume_data['Close']
        
        # Part 1: Standard volume calculation (using all data)
        avg_volume = volume_data.mean()
        avg_price = price_data.mean()
        avg_dollar_volume = avg_volume * avg_price
        volume_threshold = 1_000_000
        volume_meets_threshold = avg_dollar_volume >= volume_threshold
        
        # Part 2: Anomaly detection (flag if any anomalies exist)
        volume_mean = volume_data.mean()
        volume_std = volume_data.std()
        anomalies_detected = 0
        no_anomalies = True
        
        if volume_std > 0:
            z_scores = abs((volume_data - volume_mean) / volume_std)
            # Detect extreme volume spikes (Z-score > 3.0)
            anomaly_mask = z_scores > 3.0
            anomalies_detected = anomaly_mask.sum()
            no_anomalies = anomalies_detected == 0
        
        # Both parts must pass for criterion 6 to pass
        criteria_met['criterion6'] = volume_meets_threshold and no_anomalies
        
        criteria_details['criterion6'] = {
            'met': criteria_met['criterion6'],
            'volume_meets_threshold': volume_meets_threshold,
            'no_anomalies': no_anomalies,
            'avg_dollar_volume': round(avg_dollar_volume, 0),
            'threshold': volume_threshold,
            'avg_volume': round(avg_volume, 0),
            'avg_price': round(avg_price, 2),
            'anomalies_detected': int(anomalies_detected),
            'total_days_analyzed': len(recent_volume_data),
            'description': f"Volume Criteria: ${avg_dollar_volume:,.0f} {'✅' if volume_meets_threshold else '❌'} (need ≥${volume_threshold:,}) AND No anomalies {'✅' if no_anomalies else '❌'} ({anomalies_detected} spikes detected). Both must pass."
        }
    else:
        criteria_met['criterion6'] = False
        criteria_details['criterion6'] = {
            'met': False,
            'volume_meets_threshold': False,
            'no_anomalies': True,
            'avg_dollar_volume': 0,
            'threshold': 1_000_000,
            'avg_volume': 0,
            'avg_price': 0,
            'anomalies_detected': 0,
            'total_days_analyzed': 0,
            'description': "Insufficient data for volume calculation"
        }
    
    # Criterion 7: Sector/Industry Trend Strength > 70 (vs SPY over 20 days)
    try:
        if stock_symbol:
            sts_score, industry_benchmark, industry_name, sts_details = calculate_relative_strength_vs_industry(df, stock_symbol)
        else:
            sts_score, industry_benchmark, industry_name, sts_details = 50.0, 'SPY', 'Unknown', {}
        
        criteria_met['criterion7'] = sts_score >= 70
        
        # Create detailed description based on STS calculation
        outperforming_days = sts_details.get('outperforming_days', 0)
        total_days = sts_details.get('total_days', 20)
        
        criteria_details['criterion7'] = {
            'met': criteria_met['criterion7'],
            'relative_strength': round(sts_score, 1),
            'threshold': 70.0,
            'industry_benchmark': industry_benchmark,
            'industry_name': industry_name,
            'outperforming_days': outperforming_days,
            'total_days': total_days,
            'description': f"Sector Trend Strength (STS): {sts_score:.1f} (need ≥70) - {industry_name} sector ({industry_benchmark}) outperformed SPY on {outperforming_days}/{total_days} days (past 20 trading days). STS={sts_score:.0f}% means sector was stronger than SPY on {sts_score:.0f}% of recent trading days"
        }
    except Exception as e:
        criteria_met['criterion7'] = False
        criteria_details['criterion7'] = {
            'met': False,
            'relative_strength': 0,
            'threshold': 70.0,
            'industry_benchmark': 'SPY',
            'industry_name': 'Unknown',
            'description': f"Sector trend strength calculation failed: {str(e)}"
        }
    
    # Calculate total criteria met
    total_criteria = 6  # 1, 2&3, 4, 5, 6, 7
    criteria_met_count = sum(criteria_met.values())
    confidence_score = (criteria_met_count / total_criteria) * 100
    
    # Pattern found if at least 4 out of 6 criteria met
    pattern_found = criteria_met_count >= 4
    
    return pattern_found, criteria_details, confidence_score

def check_momentum_pattern_custom(
    hist_data: pd.DataFrame,
    min_percentage_move: float = 30.0,
    max_consolidation_range: float = 10.0,
    narrow_range_multiplier: float = 0.7,
    volume_spike_threshold: float = 1.5,
    hod_distance_threshold: float = 0.05,
    sma_distance_threshold: float = 15.0,
    correlation_threshold: float = 0.7,
    volatility_threshold: float = 0.05,
    min_criteria_met: int = 6,
    min_data_days: int = 200,
    require_all_sma: bool = True,
    require_both_ma_trending: bool = True,
    enabled_criteria: list = None
) -> tuple[bool, MomentumCriteria, float]:
    """
    Parameterized momentum pattern detection with customizable criteria.
    
    Args:
        hist_data: Historical stock data
        min_percentage_move: Minimum % move prior to consolidation (default 30%)
        max_consolidation_range: Maximum consolidation range % (default 10%)
        narrow_range_multiplier: ATR multiplier for narrow range (default 0.7)
        volume_spike_threshold: Volume spike multiplier (default 1.5x)
        hod_distance_threshold: Max distance from HOD (default 0.05 = 5%)
        sma_distance_threshold: Max distance from SMA20 % (default 15%)
        correlation_threshold: Minimum price correlation (default 0.7)
        volatility_threshold: Maximum volatility (default 0.05)
        min_criteria_met: Minimum criteria to meet for pattern (default 6)
        min_data_days: Minimum days of data required (default 200)
        require_all_sma: Whether to require above ALL SMAs (default True)
        require_both_ma_trending: Whether to require BOTH MAs trending up (default True)
        enabled_criteria: List of criteria numbers to check (1-9), None means all
    """
    if len(hist_data) < min_data_days:
        return False, None, 0.0
    
    df = calculate_moving_averages(hist_data)
    df['ATR'] = calculate_atr(df)
    
    criteria_met = 0
    total_criteria = 9
    
    if enabled_criteria is None:
        enabled_criteria = list(range(1, 10))  # All criteria 1-9
    
    # Criterion 1: Large Percentage Move Prior to Consolidation
    criterion1_met = False
    percentage_move = 0
    if 1 in enabled_criteria:
        lookback_period = min(90, len(df) - 20)
        pre_consolidation_data = df.iloc[-lookback_period:-20]
        
        if len(pre_consolidation_data) > 0:
            low_price = pre_consolidation_data['Low'].min()
            high_price = pre_consolidation_data['High'].max()
            percentage_move = ((high_price - low_price) / low_price) * 100 if low_price > 0 else 0
            criterion1_met = percentage_move >= min_percentage_move
            if criterion1_met:
                criteria_met += 1

    criterion1 = {
        "met": bool(criterion1_met),
        "percentage_move": round(float(percentage_move), 2),
        "threshold": min_percentage_move,
        "description": f"Pre-consolidation move: {percentage_move:.1f}% (need {min_percentage_move}%+)"
    }
    
    # Criterion 2: Extended Consolidation
    criterion2_met = False
    range_percentage = 100
    if 2 in enabled_criteria:
        consolidation_data = df.iloc[-20:]
        if len(consolidation_data) >= 3:
            price_range = (consolidation_data['High'].max() - consolidation_data['Low'].min())
            avg_price = consolidation_data['Close'].mean()
            range_percentage = (price_range / avg_price) * 100 if avg_price > 0 else 100
            
            criterion2_met = range_percentage <= max_consolidation_range and len(consolidation_data) >= 3
            if criterion2_met:
                criteria_met += 1

    criterion2 = {
        "met": bool(criterion2_met),
        "consolidation_days": int(len(df.iloc[-20:])),
        "range_percentage": round(float(range_percentage), 2),
        "description": f"Consolidation: {len(df.iloc[-20:])} days, {range_percentage:.1f}% range"
    }
    
    # Criterion 3: Narrow Range Days Prior to Breakout
    criterion3_met = False
    avg_recent_range = 0
    recent_atr = 0
    if 3 in enabled_criteria:
        recent_atr = df['ATR'].iloc[-20:].mean() if not df['ATR'].iloc[-20:].isna().all() else 0
        daily_ranges = (df['High'] - df['Low']).iloc[-10:]
        avg_recent_range = daily_ranges.mean()
        
        criterion3_met = recent_atr > 0 and avg_recent_range <= recent_atr * narrow_range_multiplier
        if criterion3_met:
            criteria_met += 1

    criterion3 = {
        "met": bool(criterion3_met),
        "avg_range": round(float(avg_recent_range), 2),
        "atr": round(float(recent_atr), 2),
        "description": f"Narrow range: avg {avg_recent_range:.2f} vs ATR {recent_atr:.2f}"
    }
    
    # Criterion 4: Above/Surfing Moving Averages
    criterion4_met = False
    above_sma10 = above_sma20 = above_sma50 = False
    ma_trending_up = False
    if 4 in enabled_criteria:
        recent_close = df['Close'].iloc[-1]
        sma10 = df['SMA10'].iloc[-1]
        sma20 = df['SMA20'].iloc[-1]
        sma50 = df['SMA50'].iloc[-1 ]
        
        above_sma10 = bool(recent_close > sma10 if not pd.isna(sma10) else False)
        above_sma20 = bool(recent_close > sma20 if not pd.isna(sma20) else False)
        above_sma50 = bool(recent_close > sma50 if not pd.isna(sma50) else False)
        
        ma10_trending_up = bool(df['SMA10'].iloc[-1] > df['SMA10'].iloc[-5] if not pd.isna(df['SMA10'].iloc[-1]) else False)
        ma20_trending_up = bool(df['SMA20'].iloc[-1] > df['SMA20'].iloc[-10] if not pd.isna(df['SMA20'].iloc[-1]) else False)
        
        if require_all_sma:
            sma_condition = above_sma10 and above_sma20 and above_sma50
        else:
            sma_condition = above_sma10 and above_sma20
            
        if require_both_ma_trending:
            ma_trending_up = ma10_trending_up and ma20_trending_up
        else:
            ma_trending_up = ma10_trending_up or ma20_trending_up
        
        criterion4_met = sma_condition and ma_trending_up
        if criterion4_met:
            criteria_met += 1

    criterion4 = {
        "met": bool(criterion4_met),
        "above_sma10": above_sma10,
        "above_sma20": above_sma20,
        "above_sma50": above_sma50,
        "ma_trending_up": bool(ma_trending_up),
        "description": f"Above MAs: SMA10({above_sma10}) SMA20({above_sma20}) SMA50({above_sma50})"
    }
    
    # Criterion 5: Increased Volume on Breakout Day
    criterion5_met = False
    volume_ratio = 0
    recent_volume = avg_volume = 0
    if 5 in enabled_criteria:
        recent_volume = df['Volume'].iloc[-1]
        avg_volume = df['Volume'].iloc[-50:-1].mean()
        volume_ratio = recent_volume / avg_volume if avg_volume > 0 else 0
        
        criterion5_met = volume_ratio >= volume_spike_threshold
        if criterion5_met:
            criteria_met += 1

    criterion5 = {
        "met": bool(criterion5_met),
        "volume_ratio": round(float(volume_ratio), 2),
        "recent_volume": int(recent_volume),
        "avg_volume": int(avg_volume),
        "description": f"Volume spike: {volume_ratio:.1f}x average"
    }
    
    # Criterion 6: Close at HOD or Near HOD on Breakout Day
    criterion6_met = False
    distance_from_hod = 1
    close_price = high_of_day = 0
    if 6 in enabled_criteria:
        last_day = df.iloc[-1]
        high_of_day = last_day['High']
        close_price = last_day['Close']
        distance_from_hod = (high_of_day - close_price) / high_of_day if high_of_day > 0 else 1
        
        criterion6_met = distance_from_hod <= hod_distance_threshold
        if criterion6_met:
            criteria_met += 1

    criterion6 = {
        "met": bool(criterion6_met),
        "distance_from_hod_pct": round(float(distance_from_hod * 100), 2),
        "close_price": round(float(close_price), 2),
        "high_of_day": round(float(high_of_day), 2),
        "description": f"Close at HOD: {(1-distance_from_hod)*100:.1f}% of daily range"
    }
    
    # Criterion 7: Stock Not Extended, Recently Consolidated
    criterion7_met = False
    distance_from_sma20 = 100
    if 7 in enabled_criteria:
        recent_close = df['Close'].iloc[-1]
        sma20 = df['SMA20'].iloc[-1]
        distance_from_sma20 = ((recent_close - sma20) / sma20 * 100) if not pd.isna(sma20) and sma20 > 0 else 100
        criterion7_met = abs(distance_from_sma20) <= sma_distance_threshold
        if criterion7_met:
            criteria_met += 1

    criterion7 = {
        "met": bool(criterion7_met),
        "distance_from_sma20": round(float(distance_from_sma20), 2),
        "description": f"Not extended: {distance_from_sma20:.1f}% from SMA20"
    }
    
    # Criterion 8: Linear and Orderly Moves
    criterion8_met = False
    correlation = 0
    if 8 in enabled_criteria:
        recent_prices = df['Close'].iloc[-20:].reset_index(drop=True)
        time_series = np.arange(len(recent_prices))
        correlation = np.corrcoef(time_series, recent_prices)[0, 1] if len(recent_prices) > 1 else 0
        
        criterion8_met = abs(correlation) >= correlation_threshold
        if criterion8_met:
            criteria_met += 1

    criterion8 = {
        "met": bool(criterion8_met),
        "correlation": round(float(correlation), 3),
        "description": f"Linear moves: correlation {correlation:.2f}"
    }
    
    # Criterion 9: Avoid Volatile/Barcode Looking Moves
    criterion9_met = False
    returns_std = avg_return = 0
    if 9 in enabled_criteria:
        returns = df['Close'].pct_change().iloc[-20:]
        returns_std = returns.std()
        avg_return = abs(returns.mean())
        
        criterion9_met = returns_std <= volatility_threshold or (avg_return > 0 and returns_std / avg_return <= 10)
        if criterion9_met:
            criteria_met += 1

    criterion9 = {
        "met": bool(criterion9_met),
        "returns_std": round(float(returns_std), 4),
        "avg_return": round(float(avg_return), 4),
        "description": f"Smooth moves: volatility {returns_std:.3f}"
    }
    
    # Compile all criteria
    criteria_details = MomentumCriteria(
        criterion1_large_move=criterion1,
        criterion2_consolidation=criterion2,
        criterion3_narrow_range=criterion3,
        criterion4_moving_averages=criterion4,
        criterion5_volume_breakout=criterion5,
        criterion6_close_at_hod=criterion6,
        criterion7_not_extended=criterion7,
        criterion8_linear_moves=criterion8,
        criterion9_avoid_barcode=criterion9
    )
    
    # Calculate confidence score
    confidence_score = float((criteria_met / total_criteria) * 100)
    
    # Pattern detection based on minimum criteria met
    pattern_found = bool(criteria_met >= min_criteria_met)
    
    return pattern_found, criteria_details, confidence_score

def generate_annotated_chart(symbol: str, df: pd.DataFrame, criteria: MomentumCriteria, move_boundaries: dict = None) -> str:
    """
    Generate a comprehensive annotated chart for momentum pattern analysis.
    Returns base64 encoded image string.
    """
    try:
        # Prepare data for mplfinance and ensure moving averages are calculated
        df_plot = df.copy()
        df_plot.index = pd.to_datetime(df_plot.index)
        
        # Ensure moving averages are calculated
        if 'SMA10' not in df_plot.columns:
            df_plot = calculate_moving_averages(df_plot)
        
        # Create addplots for moving averages, only if they exist and have data
        addplots = []
        if 'SMA10' in df_plot.columns and not df_plot['SMA10'].isna().all():
            addplots.append(mpf.make_addplot(df_plot['SMA10'], color='blue', width=1))
        if 'SMA20' in df_plot.columns and not df_plot['SMA20'].isna().all():
            addplots.append(mpf.make_addplot(df_plot['SMA20'], color='orange', width=1))
        if 'SMA50' in df_plot.columns and not df_plot['SMA50'].isna().all():
            addplots.append(mpf.make_addplot(df_plot['SMA50'], color='red', width=1.5))
        
        # Create the plot
        plot_kwargs = {
            'data': df_plot,
            'type': 'candle',
            'style': 'yahoo',
            'volume': True,
            'figsize': (16, 10),
            'returnfig': True,
            'title': f'{symbol} - 5 Star Momentum Pattern Analysis'
        }
        
        # Only add addplot if we have moving averages to plot
        if addplots:
            plot_kwargs['addplot'] = addplots
            
        fig, axes = mpf.plot(**plot_kwargs)
        
        # Add annotations
        ax_main = axes[0]  # Main price chart
        ax_vol = axes[1]   # Volume chart
        
        # Highlight consolidation period if move boundaries are provided
        if move_boundaries and 'end_candle' in move_boundaries:
            move_end_idx = move_boundaries['end_candle']
            if move_end_idx >= 0 and move_end_idx < len(df_plot):
                # Consolidation period starts after the move ends
                consolidation_start_idx = move_end_idx + 1
                if consolidation_start_idx < len(df_plot):
                    # Get consolidation period data
                    consolidation_data = df_plot.iloc[consolidation_start_idx:]
                    
                    # Highlight consolidation period with a light blue background
                    for i, (date, row) in enumerate(consolidation_data.iterrows()):
                        # Create a rectangle for each consolidation candle
                        rect = plt.Rectangle(
                            (i + consolidation_start_idx - 0.4, row['Low'] * 0.99), 
                            0.8, 
                            (row['High'] - row['Low']) * 1.02,
                            facecolor='lightblue', 
                            alpha=0.3, 
                            edgecolor='none'
                        )
                        ax_main.add_patch(rect)
        
        # Annotation positions (using data coordinates)
        last_date = df_plot.index[-1]
        last_price = df_plot['Close'].iloc[-1]
        
        # Breakout day annotation
        if hasattr(criteria, 'criterion6_close_at_hod') and criteria.criterion6_close_at_hod.get('met', False):
            ax_main.annotate('Breakout Day\n(Close at HOD)', 
                           xy=(last_date, last_price),
                           xytext=(last_date - pd.Timedelta(days=10), last_price * 1.05),
                           arrowprops=dict(arrowstyle='->', color='green', lw=2),
                           fontsize=10, color='green', weight='bold',
                           bbox=dict(boxstyle="round,pad=0.3", facecolor='lightgreen', alpha=0.7))
        
        # Volume spike annotation
        if hasattr(criteria, 'criterion5_volume_breakout') and criteria.criterion5_volume_breakout.get('met', False):
            last_volume = df_plot['Volume'].iloc[-1]
            ax_main.annotate('Volume Spike\n' + f"{criteria.criterion5_volume_breakout.get('volume_ratio', 0):.1f}x avg",
                          xy=(last_date, last_volume),
                          xytext=(last_date - pd.Timedelta(days=15), last_volume * 1.3),
                          arrowprops=dict(arrowstyle='->', color='purple', lw=2),
                          fontsize=9, color='purple', weight='bold',
                          bbox=dict(boxstyle="round,pad=0.3", facecolor='plum', alpha=0.7))
        
        # Consolidation period annotation
        if hasattr(criteria, 'criterion2_consolidation') and criteria.criterion2_consolidation.get('met', False):
            consolidation_start = df_plot.index[-20]
            consolidation_price = df_plot['Close'].iloc[-20:].mean()
            ax_main.annotate('Consolidation Zone\n' + f"{criteria.criterion2_consolidation.get('consolidation_days', 0)} days",
                           xy=(consolidation_start, consolidation_price),
                           xytext=(consolidation_start - pd.Timedelta(days=5), consolidation_price * 0.95),
                           arrowprops=dict(arrowstyle='->', color='blue', lw=2),
                           fontsize=9, color='blue', weight='bold',
                           bbox=dict(boxstyle="round,pad=0.3", facecolor='lightblue', alpha=0.7))
        
        # Large move annotation
        if hasattr(criteria, 'criterion1_large_move') and criteria.criterion1_large_move.get('met', False):
            move_start = df_plot.index[-90] if len(df_plot) > 90 else df_plot.index[0]
            move_price = df_plot['Close'].iloc[-90] if len(df_plot) > 90 else df_plot['Close'].iloc[0]
            ax_main.annotate(f"Big Uptrend\n{criteria.criterion1_large_move.get('percentage_move', 0):.1f}% move",
                           xy=(move_start, move_price),
                           xytext=(move_start + pd.Timedelta(days=20), move_price * 0.9),
                           arrowprops=dict(arrowstyle='->', color='red', lw=2),
                           fontsize=9, color='red', weight='bold',
                           bbox=dict(boxstyle="round,pad=0.3", facecolor='lightcoral', alpha=0.7))
        
        # MA surfing annotation
        if hasattr(criteria, 'criterion4_moving_averages') and criteria.criterion4_moving_averages.get('met', False):
            ma_date = df_plot.index[-10]
            ma_price = df_plot['SMA20'].iloc[-10]
            ax_main.annotate('Surfing MAs',
                           xy=(ma_date, ma_price),
                           xytext=(ma_date + pd.Timedelta(days=5), ma_price * 0.98),
                           arrowprops=dict(arrowstyle='->', color='orange', lw=2),
                           fontsize=9, color='orange', weight='bold',
                           bbox=dict(boxstyle="round,pad=0.3", facecolor='moccasin', alpha=0.7))
        
        # Add legend for moving averages
        ax_main.legend(['SMA10', 'SMA20', 'SMA50'], loc='upper left')
        
        # Save to base64
        buf = io.BytesIO()
        fig.savefig(buf, format='png', bbox_inches='tight', dpi=100)
        buf.seek(0)
        img_base64 = base64.b64encode(buf.read()).decode('utf-8')
        buf.close()
        plt.close(fig)
        
        return f"data:image/png;base64,{img_base64}"
        
    except Exception as e:
        print(f"Error generating chart for {symbol}: {e}")
        return None

def get_cache_key(symbol: str, range_param: str) -> str:
    return f"{symbol}_{range_param}"

def is_cache_valid(timestamp: float) -> bool:
    return time.time() - timestamp < CACHE_DURATION

def format_timestamps(timestamps):
    formatted = []
    for ts in timestamps:
        if hasattr(ts, 'strftime'):
            formatted.append(ts.strftime('%Y-%m-%d %H:%M:%S'))
        else:
            formatted.append(str(ts))
    return formatted

# Watchlist file management
WATCHLIST_FILE = Path("watchlist.json")  # Legacy single watchlist
WATCHLISTS_FILE = Path("watchlists.json")  # New multiple watchlists

def load_watchlist() -> List[str]:
    """Load legacy single watchlist from disk (backward compatibility)"""
    try:
        if WATCHLIST_FILE.exists():
            with open(WATCHLIST_FILE, 'r') as f:
                data = json.load(f)
                return data.get('symbols', [])
        return []
    except Exception as e:
        print(f"Error loading watchlist: {e}")
        return []

def save_watchlist(symbols: List[str]) -> None:
    """Save legacy single watchlist to disk (backward compatibility)"""
    try:
        data = {'symbols': symbols}
        with open(WATCHLIST_FILE, 'w') as f:
            json.dump(data, f, indent=2)
    except Exception as e:
        print(f"Error saving watchlist: {e}")
        raise HTTPException(status_code=500, detail="Failed to save watchlist")

def load_watchlists() -> Dict[str, Any]:
    """Load all watchlists from disk"""
    try:
        if WATCHLISTS_FILE.exists():
            with open(WATCHLISTS_FILE, 'r') as f:
                data = json.load(f)
                return data
        return {'watchlists': []}
    except Exception as e:
        print(f"Error loading watchlists: {e}")
        return {'watchlists': []}

def save_watchlists(watchlists: Dict[str, Any]) -> None:
    """Save all watchlists to disk"""
    try:
        with open(WATCHLISTS_FILE, 'w') as f:
            json.dump(watchlists, f, indent=2)
    except Exception as e:
        print(f"Error saving watchlists: {e}")
        raise HTTPException(status_code=500, detail="Failed to save watchlists")

def generate_watchlist_id() -> str:
    """Generate a unique ID for a new watchlist"""
    import uuid
    return str(uuid.uuid4())[:8]

@app.get("/")
async def root():
    return {"message": "Advanced Momentum Trading Strategy API", "version": "2.0.0"}

@app.get("/ticker/{symbol}")
async def get_ticker_data(
    symbol: str,
    range: str = Query(default="1d", regex="^(1d|1w|1m|3m|6m|1y|5y|max)$")
):
    """Get ticker data for stocks and crypto with caching support."""
    cache_key = get_cache_key(symbol.upper(), range)
    
    # Check cache first
    if cache_key in cache and is_cache_valid(cache[cache_key]['timestamp']):
        return cache[cache_key]['data']
    
    try:
        ticker = yf.Ticker(symbol.upper())
        
        # Map range to yfinance period and interval
        period_map = {
            "1d": "1d", "1w": "5d", "1m": "1mo", "3m": "3mo",
            "6m": "6mo", "1y": "1y", "5y": "5y", "max": "max"
        }
        interval_map = {
            "1d": "5m",  # Use 5-minute interval for intraday
            "1w": "1d", "1m": "1d", "3m": "1d",
            "6m": "1d", "1y": "1d", "5y": "1d", "max": "1d"
        }
        
        # Add timeout to yfinance history call
        def fetch_data():
            try:
                # Skip the hanging .info call and just get history data
                if range == "1d":
                    hist = ticker.history(period=period_map[range], interval=interval_map[range], timeout=8)
                else:
                    hist = ticker.history(period=period_map[range], timeout=8)
                
                if hist.empty:
                    return None, None
                    
                # Try to get basic info but with fallback
                try:
                    info = ticker.info
                    current_price = info.get('regularMarketPrice', hist['Close'].iloc[-1])
                    company_name = info.get('longName', info.get('shortName', symbol.upper()))
                except:
                    # Fallback if .info fails
                    current_price = hist['Close'].iloc[-1]
                    company_name = symbol.upper()
                
                return hist, {
                    'current_price': current_price,
                    'name': company_name
                }
            except Exception as e:
                print(f"Error in fetch_data for {symbol}: {e}")
                return None, None
        
        with concurrent.futures.ThreadPoolExecutor() as executor:
            future = executor.submit(fetch_data)
            try:
                hist, info_data = future.result(timeout=10)
            except concurrent.futures.TimeoutError:
                raise HTTPException(status_code=504, detail="Timeout fetching data from Yahoo Finance. Please try again later.")
        
        if hist is None or hist.empty:
            raise HTTPException(status_code=404, detail=f"No historical data found for ticker '{symbol}'")
        
        # Calculate daily change
        current_price = info_data['current_price']
        previous_close = hist['Close'].iloc[-2] if len(hist) > 1 else current_price
        daily_change = current_price - previous_close
        daily_change_percent = (daily_change / previous_close * 100) if previous_close != 0 else 0
        
        response_data = TickerData(
            symbol=symbol.upper(),
            name=info_data['name'],
            current_price=float(current_price),
            daily_change=float(daily_change),
            daily_change_percent=float(daily_change_percent),
            timestamps=format_timestamps(hist.index.tolist()),
            prices=hist['Close'].tolist(),
            highs=hist['High'].tolist(),
            lows=hist['Low'].tolist(),
            opens=hist['Open'].tolist(),
            volumes=hist['Volume'].fillna(0).astype(int).tolist()
        )
        
        # Cache the response
        cache[cache_key] = {'data': response_data, 'timestamp': time.time()}
        return response_data
        
    except Exception as e:
        if isinstance(e, HTTPException):
            raise e
        raise HTTPException(status_code=500, detail=f"Error fetching data for '{symbol}': {str(e)}")

class ScreeningRequest(BaseModel):
    symbols: Optional[List[str]] = None
    criteria: MomentumCriteria
    include_bad_setups: bool = False

class WatchlistSymbol(BaseModel):
    symbol: str

class WatchlistResponse(BaseModel):
    symbols: List[str]

class WatchlistCreate(BaseModel):
    name: str
    description: Optional[str] = None

class WatchlistItem(BaseModel):
    id: str
    name: str
    description: Optional[str] = None
    symbols: List[str]
    created_at: str
    updated_at: str

class WatchlistsResponse(BaseModel):
    watchlists: List[WatchlistItem]

@app.post("/screen_momentum", response_model=List[ScreenResult])
async def screen_momentum(request: ScreeningRequest):
    """
    Screen stocks for momentum patterns using updated 9-criteria system.
    
    This endpoint implements the "5 Star Trading Setup/Pattern Checklist" with:
    1. Large percentage move within last 30 days (>3 ADR)
    2&3. Consolidation pattern with volume and range analysis
    4. MA10 tolerance (3-4% above or below)
    7. Reconsolidation after breakout
    8. Linear and orderly moves
    9. Avoid barcode patterns
    
    Criteria 5 and 6 have been removed as requested.
    """
    results = []
    
    # Use provided symbols or get comprehensive list
    if request.symbols and len(request.symbols) > 0:
        symbols_to_screen = request.symbols
    else:
        symbols_to_screen = get_comprehensive_stock_list()
    
    total_symbols = len(symbols_to_screen)
    processed_count = 0
    
    for symbol in symbols_to_screen:
        try:
            # Clean symbol
            clean_symbol = symbol.replace('$', '').replace('/', '').replace('-', '').upper().strip()
            if not clean_symbol or len(clean_symbol) > 6:
                processed_count += 1
                continue
                
            # Fetch data
            ticker = yf.Ticker(clean_symbol)
            hist = ticker.history(period="3mo")  # 3 months for analysis
            
            if hist.empty or len(hist) < 50:
                processed_count += 1
                continue
            
            # Run momentum analysis using updated function
            pattern_found, criteria_details, confidence_score = check_momentum_pattern(hist, clean_symbol)
            
            # Get company name
            try:
                info = ticker.info
                company_name = info.get('longName', info.get('shortName', clean_symbol)) if info else clean_symbol
            except:
                company_name = clean_symbol
            
            # Determine pattern strength
            if confidence_score >= 80:
                strength = "Strong"
            elif confidence_score >= 60:
                strength = "Moderate"
            else:
                strength = "Weak"
            
            # Create criteria met dictionary
            criteria_met = {
                'large_move': criteria_details.get('criterion1', {}).get('met', False),
                'consolidation': criteria_details.get('criterion2_3', {}).get('met', False),
                'above_50_sma': criteria_details.get('criterion4', {}).get('met', False),
                'adr_range': criteria_details.get('criterion5', {}).get('met', False),
                'avg_volume': criteria_details.get('criterion6', {}).get('met', False),
                'industry_strength': criteria_details.get('criterion7', {}).get('met', False)
            }
            
            total_met = sum(criteria_met.values())
            
            result = ScreenResult(
                symbol=clean_symbol,
                criteria_met=criteria_met,
                total_met=total_met,
                pattern_strength=strength,
                confidence_score=confidence_score,
                name=company_name
            )
            
            results.append(result)
            
            processed_count += 1
            
        except Exception as e:
            print(f"Error processing {symbol}: {str(e)}")
            processed_count += 1
            continue
    
    # Sort by total criteria met and confidence
    sorted_results = sorted(results, key=lambda x: (x.total_met, x.pattern_strength), reverse=True)
    return sorted_results

@app.post("/screen_momentum_stream")
async def screen_momentum_stream(request: ScreeningRequest):
    """
    Stream momentum screening results with real-time progress updates.
    Uses Server-Sent Events (SSE) to provide live progress feedback.
    """
    async def generate():
        results = []
        
        # Use provided symbols or get comprehensive list
        if request.symbols and len(request.symbols) > 0:
            symbols_to_screen = request.symbols
        else:
            symbols_to_screen = get_comprehensive_stock_list()
        
        total_symbols = len(symbols_to_screen)
        processed_count = 0
        
        # Send initial progress
        initial_data = {'type': 'progress', 'current': 0, 'total': total_symbols, 'percent': 0, 'current_symbol': 'Initializing...', 'message': 'Starting screening process...'}
        print(f"Backend sending initial progress: {initial_data}")  # Debug log
        yield f"data: {json.dumps(initial_data)}\n\n"
        
        for symbol in symbols_to_screen:
            # Check for cancellation periodically
            await asyncio.sleep(0)  # Allow other tasks to run and check for cancellation
            
            try:
                # Clean symbol
                clean_symbol = symbol.replace('$', '').replace('/', '').replace('-', '').upper().strip()
                if not clean_symbol or len(clean_symbol) > 6:
                    processed_count += 1
                    percent = int((processed_count / total_symbols) * 100)
                    yield f"data: {json.dumps({'type': 'progress', 'current': processed_count, 'total': total_symbols, 'percent': percent, 'current_symbol': clean_symbol, 'message': f'Skipping invalid symbol: {clean_symbol}'})}\n\n"
                    continue
                
                # Send progress update before processing
                percent = int((processed_count / total_symbols) * 100)
                progress_data = {'type': 'progress', 'current': processed_count, 'total': total_symbols, 'percent': percent, 'current_symbol': clean_symbol, 'message': f'Analyzing {clean_symbol}...'}
                print(f"Backend sending progress: {progress_data}")  # Debug log
                yield f"data: {json.dumps(progress_data)}\n\n"
                
                # Fetch data with timeout protection
                try:
                    ticker = yf.Ticker(clean_symbol)
                    hist = await asyncio.wait_for(
                        asyncio.get_event_loop().run_in_executor(
                            None, lambda: ticker.history(period="3mo", timeout=10)
                        ), 
                        timeout=15  # 15-second total timeout per symbol
                    )
                except asyncio.TimeoutError:
                    processed_count += 1
                    percent = int((processed_count / total_symbols) * 100)
                    yield f"data: {json.dumps({'type': 'progress', 'current': processed_count, 'total': total_symbols, 'percent': percent, 'current_symbol': clean_symbol, 'message': f'Timeout fetching data for {clean_symbol}'})}\n\n"
                    continue
                
                # Check for cancellation after data fetch
                await asyncio.sleep(0)
                
                if hist.empty or len(hist) < 50:
                    processed_count += 1
                    percent = int((processed_count / total_symbols) * 100)
                    yield f"data: {json.dumps({'type': 'progress', 'current': processed_count, 'total': total_symbols, 'percent': percent, 'current_symbol': clean_symbol, 'message': f'Insufficient data for {clean_symbol}'})}\n\n"
                    continue
                
                # Run momentum analysis using updated function with timeout protection
                try:
                    pattern_found, criteria_details, confidence_score = await asyncio.wait_for(
                        asyncio.get_event_loop().run_in_executor(
                            None, lambda: check_momentum_pattern(hist, clean_symbol)
                        ),
                        timeout=10  # 10-second timeout for momentum pattern analysis
                    )
                except asyncio.TimeoutError:
                    print(f"⏰ Timeout during momentum analysis for {clean_symbol}")
                    processed_count += 1
                    percent = int((processed_count / total_symbols) * 100)
                    yield f"data: {json.dumps({'type': 'progress', 'current': processed_count, 'total': total_symbols, 'percent': percent, 'current_symbol': clean_symbol, 'message': f'Timeout analyzing {clean_symbol}'})}\n\n"
                    continue
                except Exception as analysis_error:
                    print(f"❌ Error during momentum analysis for {clean_symbol}: {analysis_error}")
                    processed_count += 1
                    percent = int((processed_count / total_symbols) * 100)
                    yield f"data: {json.dumps({'type': 'progress', 'current': processed_count, 'total': total_symbols, 'percent': percent, 'current_symbol': clean_symbol, 'message': f'Error analyzing {clean_symbol}'})}\n\n"
                    continue
                
                # Get company name with timeout protection
                try:
                    info = await asyncio.wait_for(
                        asyncio.get_event_loop().run_in_executor(
                            None, lambda: ticker.info
                        ), 
                        timeout=5  # 5-second timeout for company info
                    )
                    company_name = info.get('longName', info.get('shortName', clean_symbol)) if info else clean_symbol
                except (asyncio.TimeoutError, Exception):
                    company_name = clean_symbol
                
                # Determine pattern strength
                if confidence_score >= 80:
                    strength = "Strong"
                elif confidence_score >= 60:
                    strength = "Moderate"
                else:
                    strength = "Weak"
                
                # Create criteria met dictionary
                criteria_met = {
                    'large_move': criteria_details.get('criterion1', {}).get('met', False),
                    'consolidation': criteria_details.get('criterion2_3', {}).get('met', False),
                    'above_50_sma': criteria_details.get('criterion4', {}).get('met', False),
                    'adr_range': criteria_details.get('criterion5', {}).get('met', False),
                    'avg_volume': criteria_details.get('criterion6', {}).get('met', False),
                    'industry_strength': criteria_details.get('criterion7', {}).get('met', False)
                }
                
                total_met = sum(criteria_met.values())
                
                result = ScreenResult(
                    symbol=clean_symbol,
                    criteria_met=criteria_met,
                    total_met=total_met,
                    pattern_strength=strength,
                    confidence_score=confidence_score,
                    name=company_name
                )
                
                # Increment counter before sending completion message
                processed_count += 1
                percent = int((processed_count / total_symbols) * 100)
                
                # Include based on criteria and include_bad_setups setting
                if total_met >= 3 or request.include_bad_setups:  # At least 3 out of 6 criteria met OR include bad setups
                    results.append(result)
                    message = f"Found pattern in {clean_symbol} ({total_met}/6 criteria)" if total_met >= 3 else f"Bad setup in {clean_symbol} ({total_met}/6 criteria)"
                    
                    # Serialize result.dict() with timeout protection
                    try:
                        result_dict = await asyncio.wait_for(
                            asyncio.get_event_loop().run_in_executor(
                                None, lambda: result.dict()
                            ),
                            timeout=2  # 2-second timeout for result serialization
                        )
                        yield f"data: {json.dumps({'type': 'result', 'result': result_dict, 'current': processed_count, 'total': total_symbols, 'percent': percent, 'current_symbol': clean_symbol, 'message': message})}\n\n"
                    except asyncio.TimeoutError:
                        print(f"⏰ Timeout serializing result for {clean_symbol}")
                        yield f"data: {json.dumps({'type': 'progress', 'current': processed_count, 'total': total_symbols, 'percent': percent, 'current_symbol': clean_symbol, 'message': f'Serialization timeout for {clean_symbol}'})}\n\n"
                    except Exception as serialize_error:
                        print(f"❌ Error serializing result for {clean_symbol}: {serialize_error}")
                        yield f"data: {json.dumps({'type': 'progress', 'current': processed_count, 'total': total_symbols, 'percent': percent, 'current_symbol': clean_symbol, 'message': f'Serialization error for {clean_symbol}'})}\n\n"
                else:
                    yield f"data: {json.dumps({'type': 'progress', 'current': processed_count, 'total': total_symbols, 'percent': percent, 'current_symbol': clean_symbol, 'message': f'No pattern found in {clean_symbol}'})}\n\n"
                
                # Yield control to event loop after each symbol to keep stream responsive
                await asyncio.sleep(0)
                
            except Exception as e:
                processed_count += 1
                percent = int((processed_count / total_symbols) * 100)
                yield f"data: {json.dumps({'type': 'error', 'error': str(e), 'current': processed_count, 'total': total_symbols, 'percent': percent, 'current_symbol': symbol, 'message': f'Error processing {symbol}: {str(e)}'})}\n\n"
                continue
        
        # Send completion message
        sorted_results = sorted(results, key=lambda x: (x.total_met, x.pattern_strength), reverse=True)
        yield f"data: {json.dumps({'type': 'complete', 'results': [r.dict() for r in sorted_results], 'total_found': len(sorted_results), 'message': 'Screening completed!'})}\n\n"
    
    return StreamingResponse(generate(), media_type="text/plain")

@app.get("/analyze/momentum_pattern/{symbol}", response_model=MomentumAnalysisResult)
async def analyze_momentum_pattern(
    symbol: str,
    period: str = Query("3mo", regex="^(3mo|6mo|1y|2y|5y|max)$", description="Historical data period for analysis")
):
    """
    Perform detailed momentum pattern analysis for a single symbol.
    Returns comprehensive analysis with annotated chart and criteria breakdown.
    """
    try:
        ticker = yf.Ticker(symbol.upper())
        hist = ticker.history(period=period)
        
        if hist.empty or len(hist) < 100:
            raise HTTPException(status_code=404, detail=f"Insufficient historical data for analysis of '{symbol}'")
        
        # Run updated momentum analysis
        pattern_found, criteria_details, confidence_score = check_momentum_pattern(hist, symbol.upper())
        
        # Determine pattern strength
        if confidence_score >= 80:
            strength = "Strong"
        elif confidence_score >= 60:
            strength = "Moderate"
        else:
            strength = "Weak"
        
        # Generate detailed analysis report
        analysis_report = f"""
MOMENTUM PATTERN ANALYSIS - {symbol.upper()}
Pattern Status: {'FOUND' if pattern_found else 'NOT FOUND'} ({confidence_score:.1f}% confidence)
Pattern Strength: {strength}

📊 DETAILED CRITERIA ANALYSIS:

1. LARGE MOVE (Enhanced with ADR/Candle Factor):
   Status: {'✅ PASSED' if criteria_details.get('criterion1', {}).get('met', False) else '❌ FAILED'}
   {criteria_details.get('criterion1', {}).get('description', 'Analysis not available')}

2. CONSOLIDATION PATTERN (Enhanced with Weighted Outlier Analysis):
   Status: {'✅ PASSED' if criteria_details.get('criterion2_3', {}).get('met', False) else '❌ FAILED'}
   {criteria_details.get('criterion2_3', {}).get('description', 'Analysis not available')}
   
   Criteria Breakdown:
   • Candle Count: {'✅' if criteria_details.get('criterion2_3', {}).get('consolidation_candles', 0) >= 3 else '❌'} {criteria_details.get('criterion2_3', {}).get('consolidation_candles', 0)} candles (need ≥3)
   • Volume: {'✅' if criteria_details.get('criterion2_3', {}).get('volume_criterion_met', False) else '❌'} {criteria_details.get('criterion2_3', {}).get('consolidation_avg_volume', 0):.0f} vs {criteria_details.get('criterion2_3', {}).get('move_avg_volume', 0):.0f} (consolidation < move)
   • Daily Range: {'✅' if criteria_details.get('criterion2_3', {}).get('range_criterion_met', False) else '❌'} {criteria_details.get('criterion2_3', {}).get('consolidation_avg_adr', 0):.1f}% vs {criteria_details.get('criterion2_3', {}).get('move_avg_adr', 0):.1f}% (consolidation < move)
   • Price Stability: {'✅' if criteria_details.get('criterion2_3', {}).get('price_criterion_met', False) else '❌'} {criteria_details.get('criterion2_3', {}).get('price_difference_adr', 0):.1f}% difference (need ≤{criteria_details.get('criterion2_3', {}).get('stability_threshold', 0):.1f}% 20-day ADR)
   • Price Floor (20% Dip Filter): {'✅' if criteria_details.get('criterion2_3', {}).get('price_floor_criterion_met', False) else '❌'} First candle: ${criteria_details.get('criterion2_3', {}).get('first_consolidation_close', 0):.2f}, Required floor: ${criteria_details.get('criterion2_3', {}).get('first_consolidation_close', 0) * 0.8:.2f}, Lowest close: ${criteria_details.get('criterion2_3', {}).get('min_consolidation_close', 0):.2f}

4. PRICE ABOVE 50 SMA:
   Status: {'✅ PASSED' if criteria_details.get('criterion4', {}).get('met', False) else '❌ FAILED'}
   {criteria_details.get('criterion4', {}).get('description', 'Analysis not available')}

5. ADR RANGE (3-20%):
   Status: {'✅ PASSED' if criteria_details.get('criterion5', {}).get('met', False) else '❌ FAILED'}
   {criteria_details.get('criterion5', {}).get('description', 'Analysis not available')}

6. VOLUME CRITERIA (Two-Part Test):
   Status: {'✅ PASSED' if criteria_details.get('criterion6', {}).get('met', False) else '❌ FAILED'}
   {criteria_details.get('criterion6', {}).get('description', 'Analysis not available')}
   
   Sub-Criteria Breakdown:
   • Volume Threshold: {'✅ PASSED' if criteria_details.get('criterion6', {}).get('volume_meets_threshold', False) else '❌ FAILED'} - ${criteria_details.get('criterion6', {}).get('avg_dollar_volume', 0):,.0f} (need ≥${criteria_details.get('criterion6', {}).get('threshold', 1000000):,})
   • No Volume Anomalies: {'✅ PASSED' if criteria_details.get('criterion6', {}).get('no_anomalies', True) else '❌ FAILED'} - {criteria_details.get('criterion6', {}).get('anomalies_detected', 0)} statistical outliers detected in {criteria_details.get('criterion6', {}).get('total_days_analyzed', 20)} days
   • Average Volume: {criteria_details.get('criterion6', {}).get('avg_volume', 0):,.0f} shares @ ${criteria_details.get('criterion6', {}).get('avg_price', 0):.2f}

7. SECTOR TREND STRENGTH (STS) ≥70:
   Status: {'✅ PASSED' if criteria_details.get('criterion7', {}).get('met', False) else '❌ FAILED'}
   {criteria_details.get('criterion7', {}).get('description', 'Analysis not available')}

📈 SUMMARY:
This stock {'shows' if pattern_found else 'does not show'} {strength.lower()} momentum pattern characteristics 
with {sum([criteria_details.get(f'criterion{i}', {}).get('met', False) for i in [1, '2_3', 4, 5, 6, 7]])} out of 6 criteria satisfied.

{'The pattern suggests potential continuation of the current trend based on the Enhanced 5 Star Trading Setup methodology.' if pattern_found else 'Consider waiting for better setup conditions or look for alternative opportunities.'}

🔧 ENHANCEMENTS APPLIED:
• Weighted outlier analysis for consolidation stability
• Dynamic threshold adjustment based on move duration  
• Corrected consolidation ADR calculation
• Liquidity validation through average volume
• Sector Trend Strength (STS) analysis measuring how often sector outperforms SPY over past 20 trading days with automatic sector ETF selection
        """.strip()
        
        # Create criteria met dictionary first
        criteria_met = {
            'large_move': criteria_details.get('criterion1', {}).get('met', False),
            'consolidation': criteria_details.get('criterion2_3', {}).get('met', False),
            'above_50_sma': criteria_details.get('criterion4', {}).get('met', False),
            'adr_range': criteria_details.get('criterion5', {}).get('met', False),
            'avg_volume': criteria_details.get('criterion6', {}).get('met', False),
            'industry_strength': criteria_details.get('criterion7', {}).get('met', False)
        }
        
        # Generate interactive chart using Plotly
        chart_html = None
        try:
            import plotly.graph_objects as go
            from plotly.subplots import make_subplots
            import plotly.utils
            import json
            
                    # Prepare data - limit to last 200 days for better performance
            df_plot = hist.tail(200).copy()
            df_plot.index = pd.to_datetime(df_plot.index)
            
            # Calculate moving averages
            df_plot['SMA10'] = df_plot['Close'].rolling(window=10).mean()
            df_plot['SMA20'] = df_plot['Close'].rolling(window=20).mean()
            df_plot['SMA50'] = df_plot['Close'].rolling(window=50).mean()
            
            # Create subplots
            fig = make_subplots(
                rows=2, cols=1,
                shared_xaxes=True,
                vertical_spacing=0.03,
                subplot_titles=(f'{symbol.upper()} Momentum Analysis - {strength} Pattern', 'Volume'),
                row_heights=[0.7, 0.3]
            )
            
            # Add candlestick chart
            fig.add_trace(
                go.Candlestick(
                    x=df_plot.index,
                    open=df_plot['Open'],
                    high=df_plot['High'],
                    low=df_plot['Low'],
                    close=df_plot['Close'],
                    name='Price',
                    increasing_line_color='#10b981',
                    decreasing_line_color='#ef4444',
                    increasing_fillcolor='#10b981',
                    decreasing_fillcolor='#ef4444'
                ),
                row=1, col=1
            )
            
            # Add moving averages with hover info
            fig.add_trace(
                go.Scatter(
                    x=df_plot.index,
                    y=df_plot['SMA10'],
                    mode='lines',
                    name='SMA10',
                    line=dict(color='#fbbf24', width=2),
                    hovertemplate='<b>SMA10</b><br>Date: %{x}<br>Price: $%{y:.2f}<extra></extra>'
                ),
                row=1, col=1
            )
            
            fig.add_trace(
                go.Scatter(
                    x=df_plot.index,
                    y=df_plot['SMA20'],
                    mode='lines',
                    name='SMA20',
                    line=dict(color='#34d399', width=2),
                    hovertemplate='<b>SMA20</b><br>Date: %{x}<br>Price: $%{y:.2f}<extra></extra>'
                ),
                row=1, col=1
            )
            
            fig.add_trace(
                go.Scatter(
                    x=df_plot.index,
                    y=df_plot['SMA50'],
                    mode='lines',
                    name='SMA50',
                    line=dict(color='#f97316', width=2),
                    hovertemplate='<b>SMA50</b><br>Date: %{x}<br>Price: $%{y:.2f}<extra></extra>'
                ),
                row=1, col=1
            )
            
            # Add volume bars
            colors = ['#10b981' if close >= open else '#ef4444' 
                     for close, open in zip(df_plot['Close'], df_plot['Open'])]
            
            fig.add_trace(
                go.Bar(
                    x=df_plot.index,
                    y=df_plot['Volume'],
                    name='Volume',
                    marker_color=colors,
                    opacity=0.7,
                    hovertemplate='<b>Volume</b><br>Date: %{x}<br>Volume: %{y:,.0f}<extra></extra>'
                ),
                row=2, col=1
            )
            
            # Highlight move up period and consolidation period using move boundaries
            if criteria_details.get('criterion1', {}).get('start_candle', -1) != -1 and criteria_details.get('criterion1', {}).get('end_candle', -1) != -1:
                start_candle = criteria_details['criterion1']['start_candle']
                end_candle = criteria_details['criterion1']['end_candle']
                
                # Convert candle indices to plot indices (accounting for the 200-day limit)
                plot_start_idx = max(0, start_candle - (len(hist) - len(df_plot)))
                plot_end_idx = max(0, end_candle - (len(hist) - len(df_plot)))
                
                if plot_start_idx < len(df_plot) and plot_end_idx < len(df_plot):
                    # Add move up period highlighting (light green)
                    fig.add_vrect(
                        x0=df_plot.index[plot_start_idx], 
                        x1=df_plot.index[plot_end_idx],
                        fillcolor="lightgreen", 
                        opacity=0.3,
                        layer="below", 
                        line_width=0
                    )
                    
                    # Add consolidation period highlighting (light blue)
                    consolidation_start_idx = plot_end_idx + 1
                    if consolidation_start_idx < len(df_plot):
                        fig.add_vrect(
                            x0=df_plot.index[consolidation_start_idx], 
                            x1=df_plot.index[-1],
                            fillcolor="lightblue", 
                            opacity=0.3,
                            layer="below", 
                            line_width=0
                        )
            
            # Add move boundary indicators if available
            if criteria_details.get('criterion1', {}).get('start_candle', -1) != -1:
                start_candle = criteria_details['criterion1']['start_candle']
                end_candle = criteria_details['criterion1']['end_candle']
                move_details = criteria_details['criterion1'].get('move_details', {})
                
                # Convert candle indices to plot indices (accounting for the 200-day limit)
                plot_start_idx = max(0, start_candle - (len(hist) - len(df_plot)))
                plot_end_idx = max(0, end_candle - (len(hist) - len(df_plot)))
                
                if plot_start_idx < len(df_plot) and plot_end_idx < len(df_plot):
                    # Add start marker (green triangle up)
                    fig.add_trace(
                        go.Scatter(
                            x=[df_plot.index[plot_start_idx]],
                            y=[df_plot.iloc[plot_start_idx]['Low'] * 0.98],  # Slightly below the low
                            mode='markers',
                            marker=dict(
                                symbol='triangle-up',
                                size=15,
                                color='#10b981',
                                line=dict(color='white', width=2)
                            ),
                            name='Move Start',
                            showlegend=False,
                            hovertemplate='<b>Move Start</b><br>Date: %{x}<br>Price: $%{y:.2f}<extra></extra>'
                        ),
                        row=1, col=1
                    )
                    
                    # Add end marker (red triangle down)
                    fig.add_trace(
                        go.Scatter(
                            x=[df_plot.index[plot_end_idx]],
                            y=[df_plot.iloc[plot_end_idx]['High'] * 1.02],  # Slightly above the high
                            mode='markers',
                            marker=dict(
                                symbol='triangle-down',
                                size=15,
                                color='#ef4444',
                                line=dict(color='white', width=2)
                            ),
                            name='Move End',
                            showlegend=False,
                            hovertemplate='<b>Move End</b><br>Date: %{x}<br>Price: $%{y:.2f}<extra></extra>'
                        ),
                        row=1, col=1
                    )
                    

            
            # Update layout for dark theme
            fig.update_layout(
                template='plotly_dark',
                plot_bgcolor='#111827',
                paper_bgcolor='#111827',
                font=dict(color='white', size=12),
                title=dict(
                    text=f'{symbol.upper()} Momentum Analysis - {strength} Pattern',
                    font=dict(size=18, color='white'),
                    x=0.5
                ),
                xaxis_rangeslider_visible=False,
                hovermode='x unified',
                legend=dict(
                    bgcolor='#111827',
                    bordercolor='#374151',
                    borderwidth=1,
                    font=dict(color='white')
                ),
                margin=dict(l=50, r=50, t=80, b=50)
            )
            
            # Update axes
            fig.update_xaxes(
                zerolinecolor='#374151',
                showgrid=True,
                gridwidth=1,
                gridcolor='rgba(55, 65, 81, 0.3)',
                title_font=dict(color='white'),
                tickfont=dict(color='white')
            )
            
            fig.update_yaxes(
                zerolinecolor='#374151',
                showgrid=True,
                gridwidth=1,
                gridcolor='rgba(55, 65, 81, 0.3)',
                title_font=dict(color='white'),
                tickfont=dict(color='white'),
                title_text="Price ($)",
                row=1, col=1
            )
            
            fig.update_yaxes(
                zerolinecolor='#374151',
                showgrid=True,
                gridwidth=1,
                gridcolor='rgba(55, 65, 81, 0.3)',
                title_font=dict(color='white'),
                tickfont=dict(color='white'),
                title_text="Volume",
                row=2, col=1
            )
            
            # Convert to HTML with more compact settings
            chart_html = fig.to_html(
                include_plotlyjs='cdn',  # Use CDN instead of embedding
                full_html=False,
                config={
                    'displayModeBar': True,
                    'displaylogo': False,
                    'modeBarButtonsToRemove': ['pan2d', 'lasso2d', 'select2d'],
                    'toImageButtonOptions': {
                        'format': 'png',
                        'filename': f'{symbol}_momentum_analysis',
                        'height': 600,
                        'width': 1000,
                        'scale': 1
                    },
                    'responsive': True
                }
            )
            
            print(f"Interactive chart generated successfully for {symbol}")
            
        except ImportError as e:
            print(f"Plotly not available: {e}")
            chart_html = None
        except Exception as chart_error:
            print(f"Error generating interactive chart for {symbol}: {chart_error}")
            chart_html = None
        
        total_criteria_met = sum(criteria_met.values())
        
        # Extract move boundaries for chart indicators
        move_boundaries = None
        if criteria_details.get('criterion1', {}).get('start_candle', -1) != -1:
            move_boundaries = {
                'start_candle': criteria_details['criterion1']['start_candle'],
                'end_candle': criteria_details['criterion1']['end_candle'],
                'move_details': criteria_details['criterion1'].get('move_details', {})
            }
        
        return MomentumAnalysisResult(
            symbol=symbol.upper(),
            pattern_found=pattern_found,
            confidence_score=confidence_score,
            analysis_report=analysis_report,
            chart_image_base64=chart_html,  # Now contains HTML instead of base64
            criteria_details=None,  # Simplified for now
            total_criteria_met=total_criteria_met,
            pattern_strength=strength,
            criteria_met=criteria_met,
            move_boundaries=move_boundaries
        )
        
    except Exception as e:
        if isinstance(e, HTTPException):
            raise e
        raise HTTPException(status_code=500, detail=f"Error analyzing momentum pattern for '{symbol}': {str(e)}")

@app.get("/screen/low_volatility", response_model=List[ScreenResult])
async def screen_low_volatility(
    symbols: Optional[List[str]] = Query(None, description="Optional list of symbols to screen"),
    period: str = Query("3mo", regex="^(1d|5d|1mo|3mo|6mo|1y|5y|max)$", description="Historical data period"),
    top_n: int = Query(20, description="Number of lowest volatility stocks to return")
):
    """Screen stocks for low volatility using comprehensive stock universe."""
    # Use provided symbols or get comprehensive list
    if symbols and len(symbols) > 0:
        stocks_to_screen = [s.upper() for s in symbols]
    else:
        stocks_to_screen = get_comprehensive_stock_list()
    
    results = []
    
    for symbol in stocks_to_screen[:100]:  # Limit for performance
        try:
            ticker = yf.Ticker(symbol.upper())
            hist = ticker.history(period=period)
            
            if hist.empty or len(hist) < 10:
                continue
                
            # Calculate daily returns and volatility
            returns = hist['Close'].pct_change().dropna()
            
            if len(returns) < 5:
                continue
                
            volatility = returns.std()
            info = ticker.info
            name = info.get('longName', info.get('shortName', symbol.upper())) if info else symbol.upper()
            
            results.append(ScreenResult(
                symbol=symbol.upper(),
                value=float(volatility),
                name=name
            ))
            
        except Exception as e:
            print(f"Error processing {symbol}: {str(e)}")
            continue
    
    # Sort by volatility (ascending) and return top_n results
    sorted_results = sorted(results, key=lambda x: x.value)
    return sorted_results[:top_n]

# Strategy management endpoints (unchanged)
@app.post("/strategies/upload")
async def upload_strategy(file: UploadFile = File(...)):
    """Upload a Python strategy file"""
    if not file.filename.endswith('.py'):
        raise HTTPException(status_code=400, detail="Only Python files are allowed")
    
    try:
        content = await file.read()
        strategy_id = f"strategy_{int(time.time())}"
        
        content_str = content.decode('utf-8')
        if 'def generate_signals(' not in content_str:
            raise HTTPException(status_code=400, detail="Strategy must contain generate_signals function")
        
        strategies[strategy_id] = {
            'id': strategy_id,
            'name': file.filename.replace('.py', ''),
            'content': content_str,
            'uploaded_at': datetime.now().isoformat()
        }
        
        return {"id": strategy_id, "name": strategies[strategy_id]['name']}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error uploading strategy: {str(e)}")

@app.get("/strategies")
async def list_strategies():
    """List all uploaded strategies"""
    return list(strategies.values())

@app.post("/data/upload")
async def upload_data(file: UploadFile = File(...)):
    """Upload historical data file"""
    if not file.filename.endswith(('.csv', '.xlsx')):
        raise HTTPException(status_code=400, detail="Only CSV and Excel files are allowed")
    
    try:
        content = await file.read()
        data_id = f"data_{int(time.time())}"
        
        uploaded_data[data_id] = {
            'id': data_id,
            'name': file.filename,
            'size': len(content),
            'uploaded_at': datetime.now().isoformat()
        }
        
        return {"id": data_id, "name": uploaded_data[data_id]['name']}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error uploading data: {str(e)}")

@app.get("/data")
async def list_data():
    """List all uploaded data files"""
    return list(uploaded_data.values())

@app.post("/backtest/run")
async def run_backtest(config: BacktestConfig):
    """Run a backtest with the given configuration"""
    try:
        if config.strategy_id not in strategies:
            raise HTTPException(status_code=404, detail="Strategy not found")
        
        if config.data_id not in uploaded_data:
            raise HTTPException(status_code=404, detail="Data not found")
        
        result_id = f"result_{int(time.time())}"
        
        result = BacktestResult(
            id=result_id,
            strategy_name=strategies[config.strategy_id]['name'],
            dataset_name=uploaded_data[config.data_id]['name'],
            performance=12.5,
            sharpe_ratio=1.85,
            max_drawdown=-8.3,
            total_trades=45,
            win_rate=0.68,
            equity_curve=[100, 102, 105, 103, 108, 112.5],
            trade_log=[{"date": "2024-01-01", "action": "BUY", "price": 100, "quantity": 100}]
        )
        
        backtest_results[result_id] = result.dict()
        return result
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error running backtest: {str(e)}")

@app.get("/backtest/results")
async def list_results():
    """List all backtest results"""
    return list(backtest_results.values())

@app.get("/backtest/results/{result_id}")
async def get_result(result_id: str):
    """Get a specific backtest result"""
    if result_id not in backtest_results:
        raise HTTPException(status_code=404, detail="Result not found")
    return backtest_results[result_id]

@app.get("/health")
async def health_check():
    return {"status": "healthy", "timestamp": datetime.now().isoformat()}

def make_json_serializable(obj):
    """Convert non-JSON-serializable objects to JSON-safe formats"""
    import json
    import numpy as np
    import pandas as pd
    from datetime import datetime, date
    from dataclasses import is_dataclass, asdict
    
    if isinstance(obj, dict):
        return {key: make_json_serializable(value) for key, value in obj.items()}
    elif isinstance(obj, list):
        return [make_json_serializable(item) for item in obj]
    elif isinstance(obj, tuple):
        return [make_json_serializable(item) for item in obj]
    elif isinstance(obj, np.bool_):
        return bool(obj)
    elif isinstance(obj, np.integer):
        return int(obj)
    elif isinstance(obj, np.floating):
        value = float(obj)
        if value != value or value == float('inf') or value == float('-inf'):
            return None
        return value
    elif isinstance(obj, np.ndarray):
        return obj.tolist()
    elif isinstance(obj, (datetime, date)):
        return obj.isoformat()
    elif pd.isna(obj):
        return None
    elif is_dataclass(obj):
        # Handle dataclass objects properly using asdict
        return make_json_serializable(asdict(obj))
    elif hasattr(obj, '__dict__'):
        # Handle objects with __dict__ by converting to dict
        return make_json_serializable(obj.__dict__)
    elif hasattr(obj, 'item'):
        # Handle numpy scalars that have .item() method
        return make_json_serializable(obj.item())
    else:
        # Fallback for built-in floats that may be NaN/Inf
        if isinstance(obj, float):
            import math
            return None if not math.isfinite(obj) else obj
        return obj


# Enhanced Momentum Backtest endpoint
@app.post("/backtest/momentum")
async def run_momentum_backtest(request: BacktestRequest):
    """
    Run enhanced momentum screener backtest for a specific ticker
    
    Returns comprehensive backtest results including performance metrics,
    trade log, chart data, highlighting periods, and animation frames.
    """
    try:
        # Import the enhanced backtester
        from enhanced_backtest_strategy import EnhancedMomentumBacktester
        
        # Extract parameters from request
        ticker = request.ticker.upper()
        period = request.period
        initial_capital = request.initial_capital
        
        print(f"🚀 Starting enhanced backtest for {ticker}")
        
        # Initialize and run backtest
        backtester = EnhancedMomentumBacktester(
            ticker=ticker,
            period=period,
            initial_capital=initial_capital
        )
        
        # Fetch data
        if not backtester.fetch_data():
            raise HTTPException(status_code=404, detail=f"Could not fetch data for ticker '{ticker}'")
        
        # Run simulation
        if not backtester.run_simulation():
            raise HTTPException(status_code=500, detail=f"Simulation failed for ticker '{ticker}'")
        
        # Generate comprehensive results
        results = backtester.generate_results()
        
        if not results["success"]:
            raise HTTPException(status_code=500, detail=results.get("error", f"Backtest failed for '{ticker}'"))
        
        # Debug: Log the results before JSON serialization
        print(f"🔍 Backend - Raw results before JSON serialization:")
        print(f"  - Trades count: {len(results.get('trades', []))}")
        print(f"  - Momentum periods count: {len(results.get('momentum_periods', []))}")
        if results.get('trades'):
            print(f"  - Sample trade: {results['trades'][0]}")
        if results.get('momentum_periods'):
            print(f"  - Sample momentum period: {results['momentum_periods'][0]}")
        
        # Convert all data to JSON-serializable format
        results = make_json_serializable(results)
        
        # Debug: Log the results after JSON serialization
        print(f"🔍 Backend - Results after JSON serialization:")
        print(f"  - Trades count: {len(results.get('trades', []))}")
        print(f"  - Momentum periods count: {len(results.get('momentum_periods', []))}")
        if results.get('trades'):
            print(f"  - Sample trade: {results['trades'][0]}")
        if results.get('momentum_periods'):
            print(f"  - Sample momentum period: {results['momentum_periods'][0]}")
        
        # Extract and format results for frontend with error handling
        metrics = results.get("results", {})
        trades = results.get("trades", [])
        price_data = results.get("price_data", [])
        momentum_periods = results.get("momentum_periods", [])
        market_events = results.get("market_events", [])
        
        # Create buy/sell signals from market events for frontend compatibility
        buy_signals = []
        sell_signals = []
        
        try:
            if market_events and isinstance(market_events, list):
                buy_signals = [
                    {"date": str(event.get("date", "")), "price": float(event.get("price", 0))}
                    for event in market_events 
                    if isinstance(event, dict) and event.get("event_type") == "buy"
                ]
                sell_signals = [
                    {"date": str(event.get("date", "")), "price": float(event.get("price", 0))}
                    for event in market_events 
                    if isinstance(event, dict) and event.get("event_type") == "sell"
                ]
        except Exception as e:
            print(f"⚠️ Warning: Error processing market events: {e}")
            buy_signals = []
            sell_signals = []
        
        # Safely extract numeric values and convert to Python types
        def safe_extract(value, default=0):
            if pd.isna(value) or value is None:
                return default
            if hasattr(value, 'item'):
                return value.item()
            return float(value) if isinstance(value, (int, float)) else default

        response_data = {
            "success": True,
            "results": {
                "total_trades": int(safe_extract(metrics.get("total_trades", 0))),
                "winning_trades": int(safe_extract(metrics.get("winning_trades", 0))),
                "losing_trades": int(safe_extract(metrics.get("losing_trades", 0))),
                "win_rate": round(safe_extract(metrics.get("win_rate", 0)), 1),
                "total_pnl": round(safe_extract(metrics.get("total_pnl", 0)), 2),
                "total_return_pct": round(safe_extract(metrics.get("total_return_pct", 0)), 2),
                "avg_trade_pnl": round(safe_extract(metrics.get("avg_trade_pnl", 0)), 2),
                "avg_win": round(safe_extract(metrics.get("avg_win", 0)), 2),
                "avg_loss": round(abs(safe_extract(metrics.get("avg_loss", 0))), 2),
                "avg_holding_days": round(safe_extract(metrics.get("avg_holding_days", 0)), 1),
                "max_drawdown": round(safe_extract(metrics.get("max_drawdown", 0)), 2),
                "sharpe_ratio": round(safe_extract(metrics.get("sharpe_ratio", 0)), 2),
                "profit_factor": round(safe_extract(metrics.get("profit_factor", 0)), 2)
            },
            "trades": make_json_serializable(trades) if trades else [],
            "price_data": make_json_serializable(price_data) if price_data else [],
            "momentum_periods": make_json_serializable(momentum_periods) if momentum_periods else [],
            "buy_signals": buy_signals,
            "sell_signals": sell_signals,
            "market_events": make_json_serializable(market_events) if market_events else [],
            "ticker": str(ticker),
            "period": str(period),
            "initial_capital": float(initial_capital),
            "chart_path": str(results.get("chart_path", ""))
        }
        
        # Backtest completed successfully
        
        return response_data
        
    except ImportError as e:
        raise HTTPException(status_code=500, detail="Enhanced backtesting module not available")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error running enhanced backtest: {str(e)}")

# Streaming backtest endpoint for live animation
@app.post("/backtest/momentum/stream")
async def stream_momentum_backtest(request: BacktestRequest):
    """
    Stream momentum screener backtest frames for live animation
    
    Returns Server-Sent Events (SSE) stream of backtest frames.
    """
    from fastapi.responses import StreamingResponse
    import asyncio
    
    async def generate():
        try:
            # Import the enhanced backtester
            from enhanced_backtest_strategy import EnhancedMomentumBacktester
            
            # Extract parameters from request
            ticker = request.ticker.upper()
            period = request.period
            initial_capital = request.initial_capital
            
            print(f"🚀 Starting streaming backtest for {ticker}")
            
            # Send initial status
            yield f"data: {json.dumps({'type': 'status', 'message': f'Starting backtest for {ticker}', 'progress': 0})}\n\n"
            
            # Initialize backtester
            backtester = EnhancedMomentumBacktester(
                ticker=ticker,
                period=period,
                initial_capital=initial_capital
            )
            
            # Fetch data with progress updates
            yield f"data: {json.dumps({'type': 'status', 'message': 'Fetching market data...', 'progress': 10})}\n\n"
            
            if not backtester.fetch_data():
                yield f"data: {json.dumps({'type': 'error', 'message': f'Could not fetch data for ticker {ticker}'})}\n\n"
                return
            
            yield f"data: {json.dumps({'type': 'status', 'message': 'Data fetched successfully', 'progress': 30})}\n\n"
            
            # Run simulation with progress updates
            yield f"data: {json.dumps({'type': 'status', 'message': 'Running simulation...', 'progress': 40})}\n\n"
            
            if not backtester.run_simulation():
                yield f"data: {json.dumps({'type': 'error', 'message': f'Simulation failed for ticker {ticker}'})}\n\n"
                return
            
            yield f"data: {json.dumps({'type': 'status', 'message': 'Simulation completed', 'progress': 80})}\n\n"
            
            # Generate results
            yield f"data: {json.dumps({'type': 'status', 'message': 'Generating results...', 'progress': 90})}\n\n"
            
            results = backtester.generate_results()
            
            if not results["success"]:
                yield f"data: {json.dumps({'type': 'error', 'message': results.get('error', f'Backtest failed for {ticker}')})}\n\n"
                return
            
            # Convert results to JSON-serializable format
            results = make_json_serializable(results)
            
            # Extract and format results
            metrics = results.get("results", {})
            trades = results.get("trades", [])
            price_data = results.get("price_data", [])
            momentum_periods = results.get("momentum_periods", [])
            market_events = results.get("market_events", [])
            
            # Create buy/sell signals
            buy_signals = []
            sell_signals = []
            
            try:
                if market_events and isinstance(market_events, list):
                    buy_signals = [
                        {"date": str(event.get("date", "")), "price": float(event.get("price", 0))}
                        for event in market_events 
                        if isinstance(event, dict) and event.get("event_type") == "buy"
                    ]
                    sell_signals = [
                        {"date": str(event.get("date", "")), "price": float(event.get("price", 0))}
                        for event in market_events 
                        if isinstance(event, dict) and event.get("event_type") == "sell"
                    ]
            except Exception as e:
                print(f"⚠️ Warning: Error processing market events: {e}")
                buy_signals = []
                sell_signals = []
            
            # Safely extract numeric values
            def safe_extract(value, default=0):
                if pd.isna(value) or value is None:
                    return default
                if hasattr(value, 'item'):
                    return value.item()
                return float(value) if isinstance(value, (int, float)) else default

            response_data = {
                "type": "complete",
                "success": True,
                "results": {
                    "total_trades": int(safe_extract(metrics.get("total_trades", 0))),
                    "winning_trades": int(safe_extract(metrics.get("winning_trades", 0))),
                    "losing_trades": int(safe_extract(metrics.get("losing_trades", 0))),
                    "win_rate": round(safe_extract(metrics.get("win_rate", 0)), 1),
                    "total_pnl": round(safe_extract(metrics.get("total_pnl", 0)), 2),
                    "total_return_pct": round(safe_extract(metrics.get("total_return_pct", 0)), 2),
                    "avg_trade_pnl": round(safe_extract(metrics.get("avg_trade_pnl", 0)), 2),
                    "avg_win": round(safe_extract(metrics.get("avg_win", 0)), 2),
                    "avg_loss": round(abs(safe_extract(metrics.get("avg_loss", 0))), 2),
                    "avg_holding_days": round(safe_extract(metrics.get("avg_holding_days", 0)), 1),
                    "max_drawdown": round(safe_extract(metrics.get("max_drawdown", 0)), 2),
                    "sharpe_ratio": round(safe_extract(metrics.get("sharpe_ratio", 0)), 2),
                    "profit_factor": round(safe_extract(metrics.get("profit_factor", 0)), 2)
                },
                "trades": make_json_serializable(trades) if trades else [],
                "price_data": make_json_serializable(price_data) if price_data else [],
                "momentum_periods": make_json_serializable(momentum_periods) if momentum_periods else [],
                "buy_signals": buy_signals,
                "sell_signals": sell_signals,
                "market_events": make_json_serializable(market_events) if market_events else [],
                "ticker": str(ticker),
                "period": str(period),
                "initial_capital": float(initial_capital),
                "chart_path": str(results.get("chart_path", ""))
            }
            
            # Send final results
            yield f"data: {json.dumps(response_data)}\n\n"
            
        except Exception as e:
            error_message = f"Error in streaming backtest: {str(e)}"
            print(f"❌ {error_message}")
            yield f"data: {json.dumps({'type': 'error', 'message': error_message})}\n\n"
    
    return StreamingResponse(
        generate(),
        media_type="text/plain",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Headers": "*",
        }
    )

# Progress tracking endpoint for long-running backtests
@app.post("/backtest/momentum/progress")
async def start_momentum_backtest_with_progress(request: BacktestRequest):
    """
    Start a momentum backtest and return a job ID for progress tracking
    """
    import uuid
    
    job_id = str(uuid.uuid4())
    
    # Store job info
    backtest_results[job_id] = {
        "status": "starting",
        "progress": 0,
        "message": f"Starting backtest for {request.ticker}",
        "created_at": datetime.now().isoformat(),
        "ticker": request.ticker,
        "period": request.period,
        "initial_capital": request.initial_capital
    }
    
    # Start backtest in background
    asyncio.create_task(run_background_backtest(job_id, request))
    
    return {"job_id": job_id, "status": "started"}

async def run_background_backtest(job_id: str, request: BacktestRequest):
    """
    Run backtest in background and update progress
    """
    try:
        from enhanced_backtest_strategy import EnhancedMomentumBacktester
        
        ticker = request.ticker.upper()
        period = request.period
        initial_capital = request.initial_capital
        
        # Update status
        backtest_results[job_id].update({
            "status": "fetching_data",
            "progress": 5,
            "message": "Fetching market data..."
        })
        
        # Initialize and fetch data
        backtester = EnhancedMomentumBacktester(
            ticker=ticker,
            period=period,
            initial_capital=initial_capital
        )
        
        if not await backtester.fetch_data():
            backtest_results[job_id].update({
                "status": "error",
                "message": f"Could not fetch data for ticker {ticker}"
            })
            return
        
        # Update status
        backtest_results[job_id].update({
            "status": "running_simulation",
            "progress": 10,
            "message": "Starting simulation..."
        })
        
        # Define progress callback function
        def update_progress(progress: float, message: str):
            # Map simulation progress (0-100) to overall progress (10-95)
            overall_progress = 10 + (progress * 0.85)  # 10% to 95%
            backtest_results[job_id].update({
                "status": "running_simulation",
                "progress": round(overall_progress, 1),
                "message": message
            })
        
        # Run simulation with progress callback
        if not await backtester.run_simulation(progress_callback=update_progress):
            backtest_results[job_id].update({
                "status": "error",
                "message": f"Simulation failed for ticker {ticker}"
            })
            return
        
        # Update status
        backtest_results[job_id].update({
            "status": "generating_results",
            "progress": 95,
            "message": "Generating results..."
        })
        
        # Generate results
        results = backtester.generate_results()
        
        if not results["success"]:
            backtest_results[job_id].update({
                "status": "error",
                "message": results.get("error", f"Backtest failed for {ticker}")
            })
            return
        
        # Convert results
        results = make_json_serializable(results)
        
        # Extract and format results
        metrics = results.get("results", {})
        trades = results.get("trades", [])
        price_data = results.get("price_data", [])
        momentum_periods = results.get("momentum_periods", [])
        market_events = results.get("market_events", [])
        
        # Create buy/sell signals
        buy_signals = []
        sell_signals = []
        
        try:
            if market_events and isinstance(market_events, list):
                buy_signals = [
                    {"date": str(event.get("date", "")), "price": float(event.get("price", 0))}
                    for event in market_events 
                    if isinstance(event, dict) and event.get("event_type") == "buy"
                ]
                sell_signals = [
                    {"date": str(event.get("date", "")), "price": float(event.get("price", 0))}
                    for event in market_events 
                    if isinstance(event, dict) and event.get("event_type") == "sell"
                ]
        except Exception as e:
            print(f"⚠️ Warning: Error processing market events: {e}")
            buy_signals = []
            sell_signals = []
        
        # Safely extract numeric values
        def safe_extract(value, default=0):
            if pd.isna(value) or value is None:
                return default
            if hasattr(value, 'item'):
                return value.item()
            return float(value)
        
        # Format final results
        final_results = {
            "success": True,
            "results": {
                "total_trades": safe_extract(metrics.get("total_trades", 0)),
                "winning_trades": safe_extract(metrics.get("winning_trades", 0)),
                "losing_trades": safe_extract(metrics.get("losing_trades", 0)),
                "win_rate": safe_extract(metrics.get("win_rate", 0)),
                "total_pnl": safe_extract(metrics.get("total_pnl", 0)),
                "total_return_pct": safe_extract(metrics.get("total_return_pct", 0)),
                "avg_trade_pnl": safe_extract(metrics.get("avg_trade_pnl", 0)),
                "avg_win": safe_extract(metrics.get("avg_win", 0)),
                "avg_loss": safe_extract(metrics.get("avg_loss", 0)),
                "avg_holding_days": safe_extract(metrics.get("avg_holding_days", 0)),
                "max_drawdown": safe_extract(metrics.get("max_drawdown", 0)),
                "sharpe_ratio": safe_extract(metrics.get("sharpe_ratio", 0)),
                "profit_factor": safe_extract(metrics.get("profit_factor", 0))
            },
            "trades": trades,
            "price_data": price_data,
            "momentum_periods": momentum_periods,
            "buy_signals": buy_signals,
            "sell_signals": sell_signals
        }
        
        # Update final status
        backtest_results[job_id].update({
            "status": "completed",
            "progress": 100,
            "message": "Backtest completed successfully",
            "results": final_results
        })
        
        print(f"✅ Backtest completed for {ticker} - Job ID: {job_id}")
        
    except Exception as e:
        print(f"❌ Error in background backtest: {e}")
        backtest_results[job_id].update({
            "status": "error",
            "message": f"Backtest failed: {str(e)}"
        })

@app.get("/backtest/progress/{job_id}")
async def get_backtest_progress(job_id: str):
    """
    Get progress of a background backtest job
    """
    if job_id not in backtest_results:
        raise HTTPException(status_code=404, detail="Job not found")
    try:
        payload = backtest_results[job_id]
        # Debug: log keys and status
        try:
            print(f"📡 Progress GET {job_id}: status={payload.get('status')}, keys={list(payload.keys())}")
        except Exception:
            pass
        # Sanitize before returning to avoid NaN/Inf JSON errors
        safe_payload = make_json_serializable(payload)
        return safe_payload
    except Exception as e:
        print(f"❌ Progress serialization error for job {job_id}: {e}")
        # Return minimal safe payload
        return {"status": "error", "message": f"Serialization error: {str(e)}"}

@app.post("/backtest/multi-symbol")
async def run_multi_symbol_backtest(request: dict):
    """
    Run multi-symbol momentum backtest with combined results
    """
    try:
        symbols = request.get("symbols", [])
        period = request.get("period", "1y")
        initial_capital = request.get("initial_capital", 10000.0)
        
        if not symbols:
            raise HTTPException(status_code=400, detail="No symbols provided")
        
        import uuid
        job_id = str(uuid.uuid4())
        backtest_results[job_id] = {
            "status": "running",
            "progress": 0,
            "message": "Starting multi-symbol backtest...",
            "created_at": datetime.now(),
            "symbols": symbols,
            "current_symbol": "",
            "individual_results": {},
            "combined_results": None
        }
        
        print(f"🚀 Starting multi-symbol backtest for {len(symbols)} symbols: {symbols}")
        
        # Start background task
        asyncio.create_task(process_multi_symbol_backtest(job_id, symbols, period, initial_capital))
        
        return {"job_id": job_id, "message": f"Multi-symbol backtest started for {len(symbols)} symbols"}
        
    except Exception as e:
        print(f"❌ Multi-symbol backtest failed: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Multi-symbol backtest failed: {str(e)}")

async def process_multi_symbol_backtest(job_id: str, symbols: list, period: str, initial_capital: float):
    """Background task to process multi-symbol backtest"""
    try:
        from enhanced_backtest_strategy import EnhancedMomentumBacktester
        
        individual_results = {}
        all_trades = []
        all_symbols_tested = []
        total_initial_capital = len(symbols) * initial_capital
        
        total_symbols = len(symbols)
        for i, symbol in enumerate(symbols):
            try:
                # Update progress
                progress = (i / total_symbols) * 100
                backtest_results[job_id].update({
                    "progress": round(progress, 1),
                    "message": f"Testing {symbol}... ({i+1}/{total_symbols})",
                    "current_symbol": symbol,
                    "symbols_completed": i,
                    "symbols_total": total_symbols,
                    "candle_progress": 0,
                    "candle_total": 0
                })
                
                print(f"📊 Processing symbol {i+1}/{len(symbols)}: {symbol}")
                
                # Initialize backtester for this symbol (copy exact pattern from working single-symbol backtest)
                try:
                    print(f"🔧 DEBUG: Creating backtester for {symbol} with period={period}, capital={initial_capital}")
                    backtester = EnhancedMomentumBacktester(
                        ticker=symbol,
                        period=period,
                        initial_capital=initial_capital
                    )
                    print(f"✅ DEBUG: Backtester created successfully for {symbol}")
                    print(f"🔧 DEBUG: Backtester attributes - ticker: {backtester.ticker}, period: {backtester.period}")
                    
                    # Fetch data (exact same pattern as working backtest)
                    print(f"🔍 DEBUG: About to call fetch_data() for {symbol}")
                    try:
                        fetch_result = await backtester.fetch_data()
                        print(f"🔧 DEBUG: fetch_data() returned {fetch_result} for {symbol}")
                        
                        if hasattr(backtester, 'daily_data'):
                            if backtester.daily_data is not None:
                                print(f"🔧 DEBUG: daily_data exists with shape {backtester.daily_data.shape} for {symbol}")
                                print(f"🔧 DEBUG: daily_data columns: {list(backtester.daily_data.columns)}")
                                print(f"🔧 DEBUG: daily_data date range: {backtester.daily_data.index[0]} to {backtester.daily_data.index[-1]}")
                            else:
                                print(f"❌ DEBUG: daily_data is None for {symbol}")
                        else:
                            print(f"❌ DEBUG: daily_data attribute doesn't exist for {symbol}")
                            
                    except Exception as fetch_error:
                        print(f"❌ DEBUG: Exception during fetch_data() for {symbol}: {type(fetch_error).__name__}: {str(fetch_error)}")
                        import traceback
                        print(f"❌ DEBUG: Full traceback: {traceback.format_exc()}")
                        fetch_result = False
                    
                    if not fetch_result:
                        print(f"❌ Could not fetch data for {symbol} - fetch_result was {fetch_result}")
                        individual_results[symbol] = {
                            "success": False,
                            "status": "failed",
                            "error": f"Could not fetch data for {symbol} - fetch returned {fetch_result}",
                            "results": {},
                            "bars_loaded": 0,
                            "trades": 0,
                            "wins_sum": 0.0,
                            "losses_sum": 0.0,
                            "profit_factor": None,
                            "profit_factor_is_infinite": False
                        }
                        continue
                    
                    print(f"✅ Data fetched for {symbol}")
                    
                    # Run simulation (exact same pattern as working backtest)
                    print(f"🔄 DEBUG: About to call run_simulation() for {symbol}")
                    try:
                        # Inject a progress callback to update candle-level progress
                        def update_progress(progress: float, message: str):
                            try:
                                backtest_results[job_id].update({
                                    "candle_progress": round(progress, 1),
                                    "candle_total": 100,
                                    "message": f"{symbol}: {message}"
                                })
                            except Exception:
                                pass
                        simulation_result = await backtester.run_simulation(progress_callback=update_progress)
                        print(f"🔧 DEBUG: run_simulation() returned {simulation_result} for {symbol}")
                        
                        if hasattr(backtester, 'backtest_frames'):
                            print(f"🔧 DEBUG: backtest_frames length: {len(backtester.backtest_frames) if backtester.backtest_frames else 0} for {symbol}")
                        
                    except Exception as sim_error:
                        print(f"❌ DEBUG: Exception during run_simulation() for {symbol}: {type(sim_error).__name__}: {str(sim_error)}")
                        import traceback
                        print(f"❌ DEBUG: Full simulation traceback: {traceback.format_exc()}")
                        simulation_result = False
                    
                    if not simulation_result:
                        print(f"❌ Simulation failed for {symbol} - simulation returned {simulation_result}")
                        individual_results[symbol] = {
                            "success": False,
                            "status": "failed",
                            "error": f"Simulation failed for {symbol} - simulation returned {simulation_result}",
                            "results": {},
                            "bars_loaded": 0,
                            "trades": 0,
                            "wins_sum": 0.0,
                            "losses_sum": 0.0,
                            "profit_factor": None,
                            "profit_factor_is_infinite": False
                        }
                        continue
                    
                    print(f"✅ Simulation completed for {symbol}")
                    
                    # Generate results (exact same pattern as working backtest)
                    print(f"📊 DEBUG: About to call generate_results() for {symbol}")
                    try:
                        results = backtester.generate_results()
                        print(f"🔧 DEBUG: generate_results() returned success={results.get('success', 'Unknown')} for {symbol}")
                        
                        if results.get("success"):
                            print(f"🔧 DEBUG: Results keys for {symbol}: {list(results.keys())}")
                            if "trades" in results:
                                print(f"🔧 DEBUG: Number of trades for {symbol}: {len(results['trades']) if results['trades'] else 0}")
                            if "results" in results:
                                print(f"🔧 DEBUG: Results metrics keys for {symbol}: {list(results['results'].keys()) if results['results'] else 'None'}")
                        else:
                            print(f"❌ DEBUG: Results generation failed for {symbol}, error: {results.get('error', 'Unknown error')}")
                            
                    except Exception as results_error:
                        print(f"❌ DEBUG: Exception during generate_results() for {symbol}: {type(results_error).__name__}: {str(results_error)}")
                        import traceback
                        print(f"❌ DEBUG: Full results traceback: {traceback.format_exc()}")
                        results = {"success": False, "error": f"Exception in generate_results: {str(results_error)}"}
                    
                    if not results["success"]:
                        print(f"❌ Results generation failed for {symbol} - success was {results.get('success')}")
                        individual_results[symbol] = {
                            "success": False,
                            "status": "failed",
                            "error": results.get("error", "Results generation failed"),
                            "results": {},
                            "bars_loaded": 0,
                            "trades": 0,
                            "wins_sum": 0.0,
                            "losses_sum": 0.0,
                            "profit_factor": None,
                            "profit_factor_is_infinite": False
                        }
                        continue
                    
                    # Build a compact per-symbol summary to keep payload small
                    # Compute robust PF and status at the per-symbol level
                    symbol_trades = results.get("trades", [])
                    trades_count = len(symbol_trades) if isinstance(symbol_trades, list) else 0
                    wins_sum = float(sum(t.get("pnl", 0) for t in symbol_trades if t.get("pnl", 0) > 0))
                    losses_sum = float(sum(t.get("pnl", 0) for t in symbol_trades if t.get("pnl", 0) < 0))  # negative or 0
                    if trades_count == 0:
                        status = "no_trades"
                        pf_value = None
                        pf_inf = False
                    elif wins_sum > 0 and losses_sum == 0:
                        status = "completed"
                        pf_value = None
                        pf_inf = True
                    elif wins_sum == 0 and losses_sum == 0:
                        status = "completed"
                        pf_value = None
                        pf_inf = False
                    else:
                        status = "completed"
                        pf_value = wins_sum / abs(losses_sum) if abs(losses_sum) > 0 else None
                        pf_inf = False

                    bars_loaded = 0
                    try:
                        if hasattr(backtester, 'daily_data') and backtester.daily_data is not None:
                            bars_loaded = int(getattr(backtester.daily_data, 'shape', [0])[0]) if hasattr(backtester.daily_data, 'shape') else len(backtester.daily_data)
                    except Exception:
                        bars_loaded = 0

                    compact_result = {
                        "success": True,
                        "status": status,
                        "error": results.get("error"),
                        "results": results.get("results", {}),
                        "bars_loaded": bars_loaded,
                        "trades": trades_count,
                        "wins_sum": round(wins_sum, 2),
                        "losses_sum": round(losses_sum, 2),
                        "profit_factor": pf_value if (pf_value is None or (isinstance(pf_value, (int, float)) and pf_value == pf_value and pf_value != float('inf') and pf_value != float('-inf'))) else None,
                        "profit_factor_is_infinite": pf_inf
                    }
                    individual_results[symbol] = make_json_serializable(compact_result)
                    all_symbols_tested.append(symbol)
                    
                    # Accumulate trades for combined metrics calculation
                    if isinstance(symbol_trades, list) and symbol_trades:
                        # Add symbol identifier to each trade for tracking
                        for trade in symbol_trades:
                            trade["symbol"] = symbol
                        all_trades.extend(symbol_trades)
                        print(f"📈 Found {len(symbol_trades)} trades for {symbol} (added to global payload)")
                    else:
                        print(f"📉 No trades found for {symbol}")
                    
                    # Calculate live combined metrics after each symbol
                    live_combined = calculate_combined_metrics(individual_results, all_trades, total_initial_capital, all_symbols_tested, strip_trades=True)
                    
                    # Update progress with live results
                    backtest_results[job_id].update({
                        "progress": round(((i + 1) / total_symbols) * 100, 1),
                        "message": f"Completed {symbol}... ({i+1}/{total_symbols})",
                        "current_symbol": symbol,
                        "symbols_completed": i + 1,
                        "symbols_total": total_symbols,
                        "candle_progress": 100,
                        "candle_total": 100,
                        "live_results": live_combined  # Add live cumulative results
                    })
                        
                    print(f"✅ {symbol} processing completed successfully")
                    
                except Exception as e:
                    print(f"❌ Error processing {symbol}: {str(e)}")
                    individual_results[symbol] = {
                        "success": False,
                        "status": "failed",
                        "error": f"Error processing {symbol}: {str(e)}",
                        "results": {},
                        "bars_loaded": 0,
                        "trades": 0,
                        "wins_sum": 0.0,
                        "losses_sum": 0.0,
                        "profit_factor": None,
                        "profit_factor_is_infinite": False
                    }
                    
            except Exception as e:
                print(f"❌ Outer error processing {symbol}: {str(e)}")
                individual_results[symbol] = {
                    "success": False,
                    "status": "failed",
                    "error": f"Outer error processing {symbol}: {str(e)}",
                    "results": {},
                    "bars_loaded": 0,
                    "trades": 0,
                    "wins_sum": 0.0,
                    "losses_sum": 0.0,
                    "profit_factor": None,
                    "profit_factor_is_infinite": False
                }
        
        # Calculate combined metrics
        combined_results = calculate_combined_metrics(individual_results, all_trades, total_initial_capital, all_symbols_tested, strip_trades=True)
        
        # Update job with final results (sanitize payload to avoid NaN/Inf)
        final_payload = {
            "status": "completed",
            "progress": 100,
            "message": "Multi-symbol backtest completed successfully",
            "individual_results": individual_results,
            "combined_results": combined_results,
            "results": combined_results,  # For frontend compatibility
            "symbols_completed": total_symbols,
            "symbols_total": total_symbols,
            "candle_progress": 100,
            "candle_total": 100
        }
        try:
            final_payload = make_json_serializable(final_payload)
        except Exception as e:
            print(f"⚠️ Warning: Failed to fully sanitize final payload: {e}")
        backtest_results[job_id].update(final_payload)
        
        print(f"✅ Multi-symbol backtest completed for {len(all_symbols_tested)}/{len(symbols)} symbols")
        
    except Exception as e:
        print(f"❌ Multi-symbol backtest processing failed: {str(e)}")
        backtest_results[job_id].update({
            "status": "error",
            "message": f"Multi-symbol backtest failed: {str(e)}"
        })

def calculate_combined_metrics(individual_results: dict, all_trades: list, total_initial_capital: float, symbols_tested: list, strip_trades: bool = False):
    """Calculate combined performance metrics across all symbols.
    If strip_trades=True, omit the heavy trades array from the result to keep payload small.
    """
    
    successful_results = {k: v for k, v in individual_results.items() if v.get("success", False)}
    
    if not successful_results:
        return {
            "success": False,
            "error": "No symbols were successfully tested",
            "results": {},
            "trades": [],
            "individual_breakdown": individual_results,
            "symbols_tested": [],
            "symbols_passed": [],
            "symbols_failed": list(individual_results.keys())
        }
    
    # Categorize symbols by profitability but only include those with trades > 0
    profitable_symbols = []
    unprofitable_symbols = []
    for symbol, result in successful_results.items():
        trades_count_sym = result.get("trades")
        if trades_count_sym is None:
            trades_count_sym = result.get("results", {}).get("total_trades", 0)
        if (trades_count_sym or 0) <= 0:
            continue  # skip no-trade symbols
        symbol_pnl = result.get("results", {}).get("total_pnl", 0)
        if symbol_pnl > 0:
            profitable_symbols.append(symbol)
        else:
            unprofitable_symbols.append(symbol)
    
    # Calculate combined metrics
    total_trades = len(all_trades)
    winning_trades = len([t for t in all_trades if t.get("pnl", 0) > 0])
    losing_trades = len([t for t in all_trades if t.get("pnl", 0) <= 0])
    
    total_pnl = sum(t.get("pnl", 0) for t in all_trades)
    total_return_pct = (total_pnl / total_initial_capital) * 100 if total_initial_capital > 0 else 0
    
    avg_trade_pnl = total_pnl / total_trades if total_trades > 0 else 0
    avg_win = sum(t.get("pnl", 0) for t in all_trades if t.get("pnl", 0) > 0) / winning_trades if winning_trades > 0 else 0
    avg_loss = abs(sum(t.get("pnl", 0) for t in all_trades if t.get("pnl", 0) <= 0) / losing_trades) if losing_trades > 0 else 0
    
    win_rate = (winning_trades / total_trades) * 100 if total_trades > 0 else 0
    
    # Calculate profit factor
    total_wins = sum(t.get("pnl", 0) for t in all_trades if t.get("pnl", 0) > 0)
    total_losses = abs(sum(t.get("pnl", 0) for t in all_trades if t.get("pnl", 0) <= 0))
    profit_factor = total_wins / total_losses if total_losses > 0 else float('inf') if total_wins > 0 else 0
    
    # Best and worst performing symbols
    symbol_performance = {}
    for symbol, result in successful_results.items():
        if result.get("results", {}).get("total_pnl") is not None:
            symbol_performance[symbol] = result["results"]["total_pnl"]
    
    best_symbol = max(symbol_performance.items(), key=lambda x: x[1]) if symbol_performance else ("N/A", 0)
    worst_symbol = min(symbol_performance.items(), key=lambda x: x[1]) if symbol_performance else ("N/A", 0)
    
    compact = {
        "success": True,
        "results": {
            "total_trades": total_trades,
            "winning_trades": winning_trades,
            "losing_trades": losing_trades,
            "win_rate": round(win_rate, 2),
            "total_pnl": round(total_pnl, 2),
            "total_return_pct": round(total_return_pct, 2),
            "avg_trade_pnl": round(avg_trade_pnl, 2),
            "avg_win": round(avg_win, 2),
            "avg_loss": round(avg_loss, 2),
            "profit_factor": round(profit_factor, 2) if profit_factor not in [float('inf'), float('-inf')] else None,
            "profit_factor_is_infinite": True if profit_factor in [float('inf'), float('-inf')] else False,
            # Count all attempted symbols rather than only passed ones to avoid under-reporting
            "symbols_tested": len(individual_results),
            "symbols_passed": len(successful_results),
            "symbols_failed": len(individual_results) - len(successful_results),
            "profitable_symbols": len(profitable_symbols),
            "unprofitable_symbols": len(unprofitable_symbols),
            "best_symbol": best_symbol[0],
            "best_symbol_pnl": round(best_symbol[1], 2),
            "worst_symbol": worst_symbol[0],
            "worst_symbol_pnl": round(worst_symbol[1], 2),
            "total_initial_capital": total_initial_capital,
            "avg_return_per_symbol": round(total_return_pct / len(successful_results), 2) if successful_results else 0
        },
        # Also return explicit lists for UI purposes
        "symbols_tested": list(individual_results.keys()),
        "symbols_tested_count": len(individual_results),
        "symbols_passed": list(successful_results.keys()),
        "symbols_failed": [k for k, v in individual_results.items() if not v.get("success", False)],
        "symbols_profitable": profitable_symbols,
        "symbols_unprofitable": unprofitable_symbols
    }
    if strip_trades:
        return compact
    else:
        compact["trades"] = all_trades
        compact["individual_breakdown"] = individual_results
        return compact

def detect_consolidation_pattern_new(df: pd.DataFrame, move_start_idx: int, move_end_idx: int, adr_20: float = None) -> tuple[bool, dict]:
    """
    Enhanced consolidation pattern detection with rolling validation and strict requirements:
    1. Number of candles in consolidation >= 3
    2. First candle of consolidation must be 1 ADR away from ADR of start of move
    3. Rolling check: if consolidation passes then fails, it cannot become a pass again (no re-pass due to averaging)
    4. Average volume during consolidation < average volume during move up
    5. Average daily range during consolidation < average daily range during move up
    6. Most recent candle is at most 1 ADR away from first consolidation candle
    7. Price floor: No close can dip below 80% of first consolidation candle close (20% dip filter)
    8. Consolidation starts immediately after end of move (one candle after)
    
    Args:
        df: DataFrame with OHLCV data
        move_start_idx: Start index of the move up period
        move_end_idx: End index of the move up period
        adr_20: 20-day ADR for price stability comparison
    
    Returns:
        tuple: (consolidation_found, consolidation_details)
    """
    if move_start_idx == -1 or move_end_idx == -1:
        return False, {}
    
    # Consolidation period starts immediately after the move up ends (one candle after)
    consolidation_start_idx = move_end_idx + 1
    
    # Check if we have enough data for consolidation
    if consolidation_start_idx >= len(df):
        return False, {}
    
    # Get consolidation period data
    consolidation_data = df.iloc[consolidation_start_idx:]
    
    # Criterion 1: Number of candles in consolidation >= 3
    consolidation_candles = len(consolidation_data)
    if consolidation_candles < 3:
        return False, {
            'met': False,
            'reason': f'Only {consolidation_candles} candles in consolidation (need >= 3)',
            'consolidation_candles': consolidation_candles
        }
    
    # Get move up period data
    move_data = df.iloc[move_start_idx:move_end_idx + 1]
    
    # Calculate ADR for the move start (for first candle validation)
    move_start_adr = ((df.iloc[move_start_idx]['High'] - df.iloc[move_start_idx]['Low']) / df.iloc[move_start_idx]['Open']) * 100
    
    # Criterion 2: First candle of consolidation should be 1 ADR away from ADR of start of move
    first_consolidation_adr = ((consolidation_data.iloc[0]['High'] - consolidation_data.iloc[0]['Low']) / consolidation_data.iloc[0]['Open']) * 100
    first_candle_criterion_met = abs(first_consolidation_adr - move_start_adr) <= (adr_20 if adr_20 is not None else 5.0)
    
    # Calculate ADR for the move up period
    move_daily_ranges = (move_data['High'] - move_data['Low']) / move_data['Open'] * 100
    move_avg_adr = move_daily_ranges.mean()
    
    # Calculate consolidation ADR starting from SECOND candle of consolidation (excluding first candle)
    # First candle of consolidation should NOT be included in ADR calculation
    if len(consolidation_data) > 1:
        consolidation_adr_data = consolidation_data.iloc[1:]  # Skip first consolidation candle
        consolidation_daily_ranges = abs(consolidation_adr_data['High'] - consolidation_adr_data['Low']) / consolidation_adr_data['Close'] * 100
    else:
        consolidation_daily_ranges = pd.Series([])  # Empty series if only 1 candle
    
    # Criterion 3: Rolling check - if consolidation passes then fails, it cannot become a pass again
    # Check each progressive period to ensure no pass->fail->pass pattern
    # ADR calculation excludes first consolidation candle for all periods
    rolling_validation_passed = True
    rolling_details = []
    
    for period_end in range(3, len(consolidation_data) + 1):  # Start checking from 3 candles
        period_data = consolidation_data.iloc[:period_end]
        # Exclude first candle from ADR calculation for this period too
        if len(period_data) > 1:
            period_adr_data = period_data.iloc[1:]  # Skip first candle
            period_adr = abs(period_adr_data['High'] - period_adr_data['Low']) / period_adr_data['Close'] * 100
            period_avg_adr = period_adr.mean()
        else:
            period_avg_adr = 0  # If only first candle, no ADR to calculate
        
        # Check if this period would pass the ADR criterion
        period_passes_adr = period_avg_adr < move_avg_adr
        
        # Check volume criterion for this period
        period_avg_volume = period_data['Volume'].mean()
        move_avg_volume = move_data['Volume'].mean()
        period_passes_volume = period_avg_volume < move_avg_volume
        
        # Overall period pass/fail
        period_passes = period_passes_adr and period_passes_volume
        
        rolling_details.append({
            'period_end': period_end,
            'period_passes': period_passes,
            'period_adr': round(period_avg_adr, 2),
            'period_volume': round(period_avg_volume, 0)
        })
        
        # Check for pass->fail pattern in sequence
        if len(rolling_details) >= 2:
            prev_passed = rolling_details[-2]['period_passes']
            curr_passed = rolling_details[-1]['period_passes']
            
            # If we had a pass->fail transition, check if we pass again later
            if prev_passed and not curr_passed:
                # Mark that we've had a failure after a pass
                for future_end in range(period_end + 1, len(consolidation_data) + 1):
                    future_data = consolidation_data.iloc[:future_end]
                    # Exclude first candle from future ADR calculation too
                    if len(future_data) > 1:
                        future_adr_data = future_data.iloc[1:]  # Skip first candle
                        future_adr = abs(future_adr_data['High'] - future_adr_data['Low']) / future_adr_data['Close'] * 100
                        future_avg_adr = future_adr.mean()
                    else:
                        future_avg_adr = 0
                    future_avg_volume = future_data['Volume'].mean()
                    
                    future_passes_adr = future_avg_adr < move_avg_adr
                    future_passes_volume = future_avg_volume < move_avg_volume
                    future_passes = future_passes_adr and future_passes_volume
                    
                    if future_passes:
                        # Found a re-pass after fail - invalidate
                        rolling_validation_passed = False
                        break
                
                if not rolling_validation_passed:
                    break
    
    # Calculate final consolidation metrics
    # ADR excludes first consolidation candle, volume includes all consolidation candles
    consolidation_avg_adr = consolidation_daily_ranges.mean() if len(consolidation_daily_ranges) > 0 else 0
    consolidation_avg_volume = consolidation_data['Volume'].mean()
    move_avg_volume = move_data['Volume'].mean()
    
    # Criterion 4: Average volume during consolidation < average volume during move up
    volume_criterion_met = consolidation_avg_volume < move_avg_volume
    
    # Criterion 5: Average daily range during consolidation < average daily range during move up
    range_criterion_met = consolidation_avg_adr < move_avg_adr
    
    # Criterion 6: Most recent candle close is at most 1 ADR away from first consolidation candle close
    first_consolidation_close = consolidation_data.iloc[0]['Close']
    most_recent_close = consolidation_data.iloc[-1]['Close']
    price_difference = abs(most_recent_close - first_consolidation_close)
    price_difference_adr = price_difference / first_consolidation_close * 100
    
    # New rule: During consolidation, price at close must never dip below 80% of the first consolidation close
    min_consolidation_close = consolidation_data['Close'].min()
    min_close_pct_of_start = (min_consolidation_close / first_consolidation_close * 100) if first_consolidation_close != 0 else 0
    price_floor_criterion_met = min_consolidation_close >= first_consolidation_close * 0.8
    
    # Use 20-day ADR if provided, otherwise fallback to consolidation ADR
    stability_threshold = adr_20 if adr_20 is not None else consolidation_avg_adr
    price_criterion_met = price_difference_adr <= stability_threshold
    
    # All criteria must be met
    consolidation_found = (
        consolidation_candles >= 3 and
        first_candle_criterion_met and
        rolling_validation_passed and
        volume_criterion_met and
        range_criterion_met and
        price_criterion_met and
        price_floor_criterion_met
    )
    
    consolidation_details = {
        'met': consolidation_found,
        'consolidation_candles': consolidation_candles,
        'consolidation_start_idx': consolidation_start_idx,
        'consolidation_end_idx': len(df) - 1,
        'first_candle_criterion_met': first_candle_criterion_met,
        'first_consolidation_adr': round(first_consolidation_adr, 2),
        'move_start_adr': round(move_start_adr, 2),
        'rolling_validation_passed': rolling_validation_passed,
        'rolling_details': rolling_details,
        'move_avg_volume': round(move_avg_volume, 0),
        'consolidation_avg_volume': round(consolidation_avg_volume, 0),
        'volume_criterion_met': volume_criterion_met,
        'move_avg_adr': round(move_avg_adr, 2),
        'consolidation_avg_adr': round(consolidation_avg_adr, 2),
        'range_criterion_met': range_criterion_met,
        'price_difference_adr': round(price_difference_adr, 2),
        'price_criterion_met': price_criterion_met,
        'min_consolidation_close': round(min_consolidation_close, 2),
        'min_close_pct_of_start': round(min_close_pct_of_start, 2),
        'price_floor_criterion_met': price_floor_criterion_met,
        'stability_threshold': round(stability_threshold, 2),
        'adr_20_used': adr_20 is not None,
        'first_consolidation_close': round(first_consolidation_close, 2),
        'most_recent_close': round(most_recent_close, 2),
        'description': (
            f"Enhanced Consolidation: {consolidation_candles} days, first candle ADR {first_consolidation_adr:.1f}% vs move start {move_start_adr:.1f}%, "
            f"rolling validation {'PASSED' if rolling_validation_passed else 'FAILED'}, volume {consolidation_avg_volume:.0f} vs {move_avg_volume:.0f}, "
            f"ADR {consolidation_avg_adr:.1f}% vs {move_avg_adr:.1f}% (excluding first candle), close diff {price_difference_adr:.1f}% (≤{stability_threshold:.1f}%), "
            f"price floor {'PASSED' if price_floor_criterion_met else 'FAILED'} (start: ${first_consolidation_close:.2f}, floor: ${first_consolidation_close * 0.8:.2f}, lowest: ${min_consolidation_close:.2f})"
        )
    }
    
    return consolidation_found, consolidation_details

# Multiple Watchlists endpoints
@app.get("/watchlists", response_model=WatchlistsResponse)
async def get_watchlists():
    """Get all watchlists"""
    watchlists_data = load_watchlists()
    watchlists = []
    for wl_data in watchlists_data.get('watchlists', []):
        watchlists.append(WatchlistItem(**wl_data))
    return WatchlistsResponse(watchlists=watchlists)

@app.post("/watchlists", response_model=WatchlistItem)
async def create_watchlist(watchlist_data: WatchlistCreate):
    """Create a new empty watchlist"""
    watchlists_data = load_watchlists()
    existing_watchlists = watchlists_data.get('watchlists', [])
    
    # Check if name already exists
    for wl in existing_watchlists:
        if wl.get('name', '').lower() == watchlist_data.name.lower():
            raise HTTPException(status_code=400, detail="Watchlist name already exists")
    
    # Create new watchlist
    new_id = generate_watchlist_id()
    now = datetime.now().isoformat()
    new_watchlist_data = {
        'id': new_id,
        'name': watchlist_data.name.strip(),
        'description': watchlist_data.description.strip() if watchlist_data.description else None,
        'symbols': [],
        'created_at': now,
        'updated_at': now
    }
    
    existing_watchlists.append(new_watchlist_data)
    save_watchlists({'watchlists': existing_watchlists})
    
    return WatchlistItem(**new_watchlist_data)

@app.post("/watchlists/{watchlist_id}/symbols", response_model=WatchlistItem)
async def add_symbol_to_watchlist(watchlist_id: str, symbol_data: WatchlistSymbol):
    """Add a symbol to a specific watchlist"""
    watchlists_data = load_watchlists()
    watchlists = watchlists_data.get('watchlists', [])
    
    # Find the watchlist
    target_watchlist = None
    for wl in watchlists:
        if wl.get('id') == watchlist_id:
            target_watchlist = wl
            break
    
    if not target_watchlist:
        raise HTTPException(status_code=404, detail="Watchlist not found")
    
    symbol = symbol_data.symbol.upper().strip()
    if not symbol:
        raise HTTPException(status_code=400, detail="Symbol cannot be empty")
    
    # Ensure symbols list exists
    if 'symbols' not in target_watchlist:
        target_watchlist['symbols'] = []
    
    if symbol not in target_watchlist['symbols']:
        target_watchlist['symbols'].append(symbol)
        target_watchlist['updated_at'] = datetime.now().isoformat()
        save_watchlists({'watchlists': watchlists})
    
    return WatchlistItem(**target_watchlist)

@app.delete("/watchlists/{watchlist_id}/symbols/{symbol}", response_model=WatchlistItem)
async def remove_symbol_from_watchlist(watchlist_id: str, symbol: str):
    """Remove a symbol from a specific watchlist"""
    watchlists_data = load_watchlists()
    watchlists = watchlists_data.get('watchlists', [])
    
    # Find the watchlist
    target_watchlist = None
    for wl in watchlists:
        if wl.get('id') == watchlist_id:
            target_watchlist = wl
            break
    
    if not target_watchlist:
        raise HTTPException(status_code=404, detail="Watchlist not found")
    
    symbol = symbol.upper().strip()
    
    if symbol in target_watchlist.get('symbols', []):
        target_watchlist['symbols'].remove(symbol)
        target_watchlist['updated_at'] = datetime.now().isoformat()
        save_watchlists({'watchlists': watchlists})
    
    return WatchlistItem(**target_watchlist)

@app.delete("/watchlists/{watchlist_id}")
async def delete_watchlist(watchlist_id: str):
    """Delete a watchlist"""
    watchlists_data = load_watchlists()
    watchlists = watchlists_data.get('watchlists', [])
    
    # Find and remove the watchlist
    updated_watchlists = [wl for wl in watchlists if wl.get('id') != watchlist_id]
    
    if len(updated_watchlists) == len(watchlists):
        raise HTTPException(status_code=404, detail="Watchlist not found")
    
    save_watchlists({'watchlists': updated_watchlists})
    
    return {"message": "Watchlist deleted successfully"}

@app.post("/watchlists/{watchlist_id}/update-prices")
async def update_watchlist_prices(watchlist_id: str):
    """Update stock prices for all symbols in a watchlist"""
    watchlists_data = load_watchlists()
    watchlists = watchlists_data.get('watchlists', [])
    
    # Find the watchlist
    target_watchlist = None
    for wl in watchlists:
        if wl.get('id') == watchlist_id:
            target_watchlist = wl
            break
    
    if not target_watchlist:
        raise HTTPException(status_code=404, detail="Watchlist not found")
    
    symbols = target_watchlist.get('symbols', [])
    updated_prices = {}
    
    for symbol in symbols:
        try:
            # Get current ticker data
            response = await get_ticker_data(symbol, "1d")
            updated_prices[symbol] = {
                'symbol': response['symbol'],
                'current_price': response['current_price'],
                'daily_change': response['daily_change'],
                'daily_change_percent': response['daily_change_percent'],
                'name': response.get('name', symbol)
            }
        except Exception as e:
            print(f"Error updating price for {symbol}: {e}")
            updated_prices[symbol] = None
    
    return {
        'watchlist_id': watchlist_id,
        'updated_prices': updated_prices,
        'timestamp': datetime.now().isoformat()
    }

# Legacy single watchlist endpoints (for backward compatibility)
@app.get("/watchlist", response_model=WatchlistResponse)
async def get_watchlist():
    """Get the current watchlist"""
    symbols = load_watchlist()
    return WatchlistResponse(symbols=symbols)

@app.post("/watchlist", response_model=WatchlistResponse)
async def add_to_watchlist(symbol_data: WatchlistSymbol):
    """Add a symbol to the watchlist"""
    symbols = load_watchlist()
    symbol = symbol_data.symbol.upper().strip()
    
    if not symbol:
        raise HTTPException(status_code=400, detail="Symbol cannot be empty")
    
    if symbol not in symbols:
        symbols.append(symbol)
        save_watchlist(symbols)
    
    return WatchlistResponse(symbols=symbols)

@app.delete("/watchlist/{symbol}", response_model=WatchlistResponse)
async def remove_from_watchlist(symbol: str):
    """Remove a symbol from the watchlist"""
    symbols = load_watchlist()
    symbol = symbol.upper().strip()
    
    if symbol in symbols:
        symbols.remove(symbol)
        save_watchlist(symbols)
    
    return WatchlistResponse(symbols=symbols)


# Real-time logging endpoints

@app.websocket("/ws/logs")
async def websocket_logs(websocket: WebSocket):
    """WebSocket endpoint for real-time log streaming"""
    client_ip = websocket.client.host if websocket.client else "unknown"
    
    try:
        await websocket.accept()
        log_info(f"New WebSocket client connected for log streaming from {client_ip}")
        
        # Subscribe to log updates
        subscriber_queue = logging_manager.subscribe()
        
        try:
            # Send connection confirmation
            await websocket.send_text(json.dumps({
                "type": "connected",
                "message": "Log streaming active"
            }))
            
            # Send recent logs first
            recent_logs = logging_manager.get_logs(limit=50)
            log_info(f"Sending {len(recent_logs)} recent log entries to client")
            
            for log_entry in recent_logs:
                try:
                    await websocket.send_text(json.dumps({
                        "type": "log",
                        "data": log_entry.to_dict()
                    }))
                except Exception as e:
                    log_error(f"Failed to send recent log entry: {e}")
                    break
            
            # Stream new logs with improved error handling
            consecutive_errors = 0
            max_consecutive_errors = 5
            
            while True:
                try:
                    # Wait for new log entry with longer timeout for long-running backtests
                    log_entry = await asyncio.wait_for(subscriber_queue.get(), timeout=60)
                    
                    # Reset error counter on successful log
                    consecutive_errors = 0
                    
                    # Send the log entry
                    try:
                        log_dict = log_entry.to_dict()
                        # Ensure context is JSON serializable
                        if log_dict.get('context'):
                            log_dict['context'] = make_json_serializable(log_dict['context'])
                        
                        await websocket.send_text(json.dumps({
                            "type": "log",
                            "data": log_dict
                        }))
                    except Exception as e:
                        # Send a safe version if serialization fails
                        try:
                            await websocket.send_text(json.dumps({
                                "type": "log",
                                "data": {
                                    "timestamp": log_entry.timestamp,
                                    "level": log_entry.level.value,
                                    "message": log_entry.message,
                                    "context": {},
                                    "module": log_entry.module,
                                    "serialization_error": str(e)
                                }
                            }))
                        except Exception as send_error:
                            log_error(f"Failed to send safe log version: {send_error}")
                            consecutive_errors += 1
                            if consecutive_errors >= max_consecutive_errors:
                                log_error(f"Too many consecutive send errors, closing connection")
                                break
                    
                except asyncio.TimeoutError:
                    # Send heartbeat to keep connection alive
                    try:
                        await websocket.send_text(json.dumps({
                            "type": "heartbeat",
                            "timestamp": datetime.now().isoformat()
                        }))
                        # Reset error counter on successful heartbeat
                        consecutive_errors = 0
                    except Exception as e:
                        log_error(f"Failed to send heartbeat: {e}")
                        consecutive_errors += 1
                        if consecutive_errors >= max_consecutive_errors:
                            log_error(f"Too many consecutive heartbeat errors, closing connection")
                            break
                        
                except Exception as e:
                    log_error(f"Error in WebSocket log streaming: {e}")
                    consecutive_errors += 1
                    if consecutive_errors >= max_consecutive_errors:
                        log_error(f"Too many consecutive errors, closing connection")
                        break
                    
        except WebSocketDisconnect:
            log_info(f"WebSocket client from {client_ip} disconnected normally")
        except Exception as e:
            log_error(f"Unexpected error in WebSocket connection from {client_ip}: {e}")
        finally:
            logging_manager.unsubscribe(subscriber_queue)
            log_info(f"WebSocket client from {client_ip} cleanup completed")
            
    except Exception as e:
        log_error(f"Failed to accept WebSocket connection from {client_ip}: {e}")
        try:
            await websocket.close(code=1011, reason="Internal server error")
        except:
            pass


@app.get("/logs/stream")
async def sse_logs():
    """Server-Sent Events endpoint for real-time log streaming"""
    async def generate():
        subscriber_queue = logging_manager.subscribe()
        
        try:
            # Send recent logs first
            recent_logs = logging_manager.get_logs(limit=50)
            for log_entry in recent_logs:
                try:
                    log_dict = log_entry.to_dict()
                    # Ensure context is JSON serializable
                    if log_dict.get('context'):
                        log_dict['context'] = make_json_serializable(log_dict['context'])
                    
                    yield f"data: {json.dumps({'type': 'log', 'data': log_dict})}\n\n"
                except Exception as e:
                    # Send a safe version if serialization fails
                    safe_data = {
                        'timestamp': log_entry.timestamp,
                        'level': log_entry.level.value,
                        'message': log_entry.message,
                        'context': {},
                        'module': log_entry.module,
                        'serialization_error': str(e)
                    }
                    yield f"data: {json.dumps({'type': 'log', 'data': safe_data})}\n\n"
            
            # Stream new logs
            while True:
                try:
                    log_entry = await asyncio.wait_for(subscriber_queue.get(), timeout=30)
                    try:
                        log_dict = log_entry.to_dict()
                        # Ensure context is JSON serializable
                        if log_dict.get('context'):
                            log_dict['context'] = make_json_serializable(log_dict['context'])
                        
                        yield f"data: {json.dumps({'type': 'log', 'data': log_dict})}\n\n"
                    except Exception as e:
                        # Send a safe version if serialization fails
                        safe_data = {
                            'timestamp': log_entry.timestamp,
                            'level': log_entry.level.value,
                            'message': log_entry.message,
                            'context': {},
                            'module': log_entry.module,
                            'serialization_error': str(e)
                        }
                        yield f"data: {json.dumps({'type': 'log', 'data': safe_data})}\n\n"
                except asyncio.TimeoutError:
                    # Send heartbeat
                    yield f"data: {json.dumps({'type': 'heartbeat'})}\n\n"
                except Exception as e:
                    log_error(f"Error in SSE log streaming: {e}")
                    break
        finally:
            logging_manager.unsubscribe(subscriber_queue)
    
    return StreamingResponse(
        generate(),
        media_type="text/plain",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Headers": "*",
        }
    )


@app.get("/logs")
async def get_logs(limit: int = Query(100, le=1000)):
    """Get recent logs"""
    logs = logging_manager.get_logs(limit=limit)
    
    # Convert logs to JSON-serializable format
    serializable_logs = []
    for log in logs:
        try:
            log_dict = log.to_dict()
            # Ensure context is JSON serializable
            if log_dict.get('context'):
                log_dict['context'] = make_json_serializable(log_dict['context'])
            serializable_logs.append(log_dict)
        except Exception as e:
            # If serialization fails, create a safe version
            serializable_logs.append({
                "timestamp": log.timestamp,
                "level": log.level.value,
                "message": log.message,
                "context": {},
                "module": log.module,
                "serialization_error": str(e)
            })
    
    return {
        "logs": serializable_logs,
        "total": len(serializable_logs)
    }


@app.delete("/logs")
async def clear_logs():
    """Clear all logs"""
    logging_manager.clear_logs()
    log_info("Log history cleared")
    return {"message": "Logs cleared successfully"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000) 