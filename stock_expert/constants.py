MIN_DAILY_WIN_RETURN = 0.04

# Strategy families that may publish picks and pilot baskets. "quant" is the
# existing rule-based ranking; "llm" is the forward-only shadow pilot (issue #66).
STRATEGY_FAMILY_QUANT = "quant"
STRATEGY_FAMILY_LLM = "llm"
STRATEGY_FAMILIES = (STRATEGY_FAMILY_QUANT, STRATEGY_FAMILY_LLM)
