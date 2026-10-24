"""Plans, tiers, pricing, and resource allowances for SellerPilot AI.

Architectural Viva Notes:
1. Tiered Multi-Tenant SaaS Economics:
   - Free Trial: 14 days full-feature trial for new merchants to test chat & bot automation.
   - Starter: ₹999/mo (99,900 paise) - 200 conversations, 1,000 LLM calls.
   - Growth: ₹2,999/mo (299,900 paise) - 1,000 conversations, 5,000 LLM calls.
   - Scale: ₹7,999/mo (799,900 paise) - 5,000 conversations, 25,000 LLM calls.
2. Graceful Resource Caps:
   - Resource limits are evaluated per billing cycle (calendar month or subscription period).
   - Once a limit is reached, automated bot processing pauses gracefully with seller notification
     and customer notice; the application never silently drops messages or crashes.
"""

from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class PlanTier:
    plan_id: str
    name: str
    price_inr: int
    price_paise: int
    interval: str  # "monthly" or "14_days"
    conversation_limit: int  # per monthly billing cycle
    llm_call_limit: int  # per monthly billing cycle
    description: str
    features: list[str]

    def to_dict(self) -> dict:
        return asdict(self)


PLANS: dict[str, PlanTier] = {
    "trial": PlanTier(
        plan_id="trial",
        name="Free Trial",
        price_inr=0,
        price_paise=0,
        interval="14_days",
        conversation_limit=50,
        llm_call_limit=250,
        description="14-day full access trial for new sellers to test conversational commerce.",
        features=[
            "14 days free access",
            "50 AI customer conversations",
            "250 LLM invocations",
            "Telegram & Instagram DM bots",
            "Catalog auto-matching",
            "Email escalation alerts",
        ],
    ),
    "starter": PlanTier(
        plan_id="starter",
        name="Starter",
        price_inr=999,
        price_paise=99900,
        interval="monthly",
        conversation_limit=200,
        llm_call_limit=1000,
        description="Ideal for boutique creators and emerging D2C brands starting with AI automation.",
        features=[
            "200 AI customer conversations / month",
            "1,000 LLM invocations / month",
            "Telegram & Instagram integration",
            "Razorpay UPI checkout in chat",
            "Standard human takeover queue",
            "Email escalation alerts",
        ],
    ),
    "growth": PlanTier(
        plan_id="growth",
        name="Growth",
        price_inr=2999,
        price_paise=299900,
        interval="monthly",
        conversation_limit=1000,
        llm_call_limit=5000,
        description="Built for scaling stores managing active order volume and multi-channel chat.",
        features=[
            "1,000 AI customer conversations / month",
            "5,000 LLM invocations / month",
            "All messaging channels (Telegram, Instagram, Website)",
            "WhatsApp & Email instant escalation alerts",
            "Priority seller takeover queue with canned replies",
            "Automated reservation expiry & stock sync",
        ],
    ),
    "scale": PlanTier(
        plan_id="scale",
        name="Scale",
        price_inr=7999,
        price_paise=799900,
        interval="monthly",
        conversation_limit=5000,
        llm_call_limit=25000,
        description="High-volume D2C brands with dedicated customer support operations.",
        features=[
            "5,000 AI customer conversations / month",
            "25,000 LLM invocations / month",
            "Unlimited team members & shared inbox",
            "Custom brand voice captioning and grounding",
            "Priority SLA and webhook retry worker",
            "Dedicated onboarding & account support",
        ],
    ),
}

DEFAULT_PLAN_ID = "starter"
FREE_TRIAL_DAYS = 14


def get_plan(plan_id: str | None) -> PlanTier:
    """Retrieve plan tier by identifier with safe fallback to Starter."""
    if not plan_id:
        return PLANS[DEFAULT_PLAN_ID]
    return PLANS.get(plan_id.lower().strip(), PLANS[DEFAULT_PLAN_ID])


def get_all_plans() -> list[dict]:
    """Return all public subscription plans formatted for API and billing frontend."""
    return [plan.to_dict() for plan in PLANS.values()]
