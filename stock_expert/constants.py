MIN_DAILY_WIN_RETURN = 0.04
# candidate_outcomes holds ranks up to here; lower ranks go to deep_candidate_outcomes (#98).
STORED_CANDIDATE_RANKS = 50

# Strategy families that may publish picks and pilot baskets. "quant" is the
# existing rule-based ranking; "llm" is the forward-only shadow pilot (issue #66).
STRATEGY_FAMILY_QUANT = "quant"
STRATEGY_FAMILY_LLM = "llm"
STRATEGY_FAMILIES = (STRATEGY_FAMILY_QUANT, STRATEGY_FAMILY_LLM)

# LLM strategy client defaults (issue #66 step 2). The model is overridable with
# STOCK_EXPERT_LLM_MODEL; a free model may be rate limited, may log prompts, and
# can be retired, so a model change means a new model_id in llm_strategy_runs.
DEFAULT_LLM_MODEL = "nvidia/nemotron-3.5-super-vl:free"
DEFAULT_LLM_TIMEOUT_SECONDS = 240.0
DEFAULT_LLM_MAX_TOKENS = 16000
DEFAULT_LLM_MAX_ATTEMPTS = 3
DEFAULT_LLM_DEADLINE_SECONDS = 360.0
# Upper bounds: larger configured values warn and fall back to the defaults.
# The first live rerank-v1 run took 91 s for 8,228 completion tokens, so the
# per-attempt timeout needs room for slower days. The deadline cap keeps at
# least 180 s of headroom under the Data & Runs launcher's 600 s routine
# subprocess timeout (web_api.py), which also covers import, review and ranking.
MAX_LLM_TIMEOUT_SECONDS = 300.0
MAX_LLM_MAX_ATTEMPTS = 5
MAX_LLM_DEADLINE_SECONDS = 420.0
