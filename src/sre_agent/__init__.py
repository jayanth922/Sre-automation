"""Multi-agent collaboration system for SRE Assistant."""

import os

# LiteLLM fetches its price table from GitHub's main branch at import unless
# told otherwise. Spend reservations and accounting price every call from that
# table, so it must be the one shipped with the locked litellm version: the
# same prices in every process and every replay, and no outbound request on
# import. Set to "False" to opt back into the live table.
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
