"""LangGraph Multi-Agent Orchestrator for SellerPilot AI.

Architectural Viva Notes:
1. Event-Driven Graph Execution: Coordinates incoming events across specialized agents:
   - "new_dm" -> routes to commerce_node (CommerceService)
   - "new_product_photo" -> routes to content_node (ContentService)
   - "low_stock" -> routes to inventory_alert_node
2. Explicit, Loggable Transitions: Every routing decision and node execution records
   structured traces into state["log_trail"], providing complete observability and auditability.
3. Conditional Escalation Branching: If the commerce agent flags an inquiry (escalate=True),
   the graph conditionally diverges to the escalation_node before termination.
4. Dependency Injection & Isolation: Services (InventoryService, ContentService, CommerceService)
   are injected at graph build time, ensuring strict protocol adherence.
"""

from core.time import utcnow
import logging
from typing import Any
from core.config import settings
from agents.commerce.agent import ConversationalCommerceAgent
from agents.inventory.agent import InventoryAgent
from core.interfaces import (
    CommerceService,
    ContentService,
    InventoryService,
    Orchestrator,
)
from core.schemas import (
    AgentAction,
    CaptionRequest,
    CaptionResult,
    Event,
    IncomingMessage,
    Intent,
    Product,
    StockStatus,
)
from core.state import SellerPilotState

logger = logging.getLogger(__name__)

# Check if langgraph is available
try:
    from langgraph.graph import END, StateGraph

    HAS_LANGGRAPH = True
except ImportError:
    HAS_LANGGRAPH = False
    END = "__END__"


class SellerPilotOrchestrator(Orchestrator):
    """Central LangGraph Orchestrator coordinating multi-agent workflows."""

    def __init__(
        self,
        inventory: InventoryService | None = None,
        content: ContentService | None = None,
        commerce: CommerceService | None = None,
    ):
        self.inventory: InventoryService | None = inventory
        self.content: ContentService | None = content
        profile = getattr(content, "profile", None)
        self.commerce: CommerceService = commerce or ConversationalCommerceAgent(
            brand_voice_profile=profile
        )
        self.inventory_agent: InventoryAgent | None = (
            InventoryAgent(inventory) if inventory else None
        )
        self.compiled_graph: Any = None

        if self.inventory and self.content:
            self.build_graph(self.inventory, self.content)

    def build_graph(self, inventory: InventoryService, content: ContentService) -> Any:
        """Assemble the workflow graph with injected service dependencies."""
        self.inventory = inventory
        self.inventory_agent = InventoryAgent(inventory)
        self.content = content

        if HAS_LANGGRAPH:
            workflow = StateGraph(SellerPilotState)

            # Register explicit nodes
            workflow.add_node("router", self._router_node)
            workflow.add_node("commerce", self._commerce_node)
            workflow.add_node("tools", self._tools_node)
            workflow.add_node("content", self._content_node)
            workflow.add_node("inventory_alert", self._inventory_alert_node)
            workflow.add_node("escalation", self._escalation_node)

            # Set entry point
            workflow.set_entry_point("router")

            # Conditional routing from router
            workflow.add_conditional_edges(
                "router",
                self._route_event_condition,
                {
                    "commerce": "commerce",
                    "tools": "tools",
                    "content": "content",
                    "inventory_alert": "inventory_alert",
                    "end": END,
                },
            )

            # Conditional routing from commerce agent
            workflow.add_conditional_edges(
                "commerce",
                self._route_commerce_condition,
                {
                    "escalation": "escalation",
                    "end": END,
                },
            )
            workflow.add_conditional_edges(
                "tools",
                self._route_commerce_condition,
                {
                    "escalation": "escalation",
                    "end": END,
                },
            )

            # Terminal nodes connect to END
            workflow.add_edge("content", END)
            workflow.add_edge("inventory_alert", END)
            workflow.add_edge("escalation", END)

            self.compiled_graph = workflow.compile()
            return self.compiled_graph
        else:
            self.compiled_graph = "internal_dag"
            return self.compiled_graph

    def process_event(self, event: Event) -> AgentAction | CaptionResult:
        """Route and execute an incoming system event through the workflow graph."""
        if not self.inventory or not self.content:
            raise RuntimeError(
                "Orchestrator must have inventory and content services injected via build_graph()."
            )

        # Initialize fresh state with default catalog, brand voice, and audit trail
        initial_state: SellerPilotState = {
            "current_event": event,
            "event_type": event.type,
            "catalog": [],
            "brand_voice": getattr(self.content, "profile", None),
            "conversation_history": [],
            "log_trail": [
                f"[{utcnow().isoformat()}] [ORCHESTRATOR_START] Dispatched event type='{event.type}'"
            ],
            "escalated": False,
        }

        if HAS_LANGGRAPH and self.compiled_graph and self.compiled_graph != "internal_dag":
            final_state = self.compiled_graph.invoke(initial_state)
        else:
            # Deterministic, explicit internal DAG matching LangGraph routing
            final_state = self._execute_internal_dag(initial_state)

        # Return primary result (AgentAction or CaptionResult)
        if final_state.get("action") is not None:
            return final_state["action"]
        elif final_state.get("caption_result") is not None:
            return final_state["caption_result"]

        # Default fallback action
        return AgentAction(
            agent="commerce",
            intent=Intent.other,
            response_text="Event processed with no action generated.",
            escalate=False,
            confidence=1.0,
        )

    # ---------------------------------------------------------
    # Explicit, Loggable Graph Nodes
    # ---------------------------------------------------------

    def _router_node(self, state: SellerPilotState) -> dict[str, Any]:
        """Node 1: Inspect event type and validate required payloads."""
        event = state.get("current_event")
        event_type = event.type if event else "unknown"
        log_entry = f"[{utcnow().isoformat()}] [ROUTER_NODE] Routing event type='{event_type}'"
        logger.info(log_entry)
        logs = list(state.get("log_trail", []))
        logs.append(log_entry)
        return {"event_type": event_type, "log_trail": logs}

    def _commerce_node(self, state: SellerPilotState) -> dict[str, Any]:
        """Node 2: Execute Conversational Commerce Agent with injected inventory service."""
        event = state["current_event"]
        payload = event.payload if event else {}

        # Reconstruct or parse IncomingMessage
        if "message" in payload and isinstance(payload["message"], dict):
            msg = IncomingMessage(**payload["message"])
        elif "text" in payload:
            msg = IncomingMessage(
                message_id=payload.get("message_id", f"msg-{int(utcnow().timestamp())}"),
                customer_id=payload.get("customer_id", "guest-user"),
                channel=payload.get("channel", "instagram"),
                text=payload["text"],
                timestamp=payload.get("timestamp", utcnow()),
            )
        else:
            msg = IncomingMessage(
                message_id="msg-default",
                customer_id="guest-user",
                channel="instagram",
                text=str(payload),
                timestamp=utcnow(),
            )

        inventory = payload.get("inventory_service") or self.inventory
        # Execute commerce agent with dependency injection and multi-turn state
        conv_state = payload.get("state") or state.get("conversation_state")
        if isinstance(self.commerce, ConversationalCommerceAgent):
            action: AgentAction = self.commerce.handle_message(
                msg,
                inventory,
                state=conv_state,
                order_lookup=payload.get("order_lookup"),
            )
        else:
            action = self.commerce.handle_message(msg, inventory, state=conv_state)  # type: ignore
        if (
            action.product_id
            and action.intent != Intent.order_request
            and hasattr(self.commerce, "phrase_grounded_response")
        ):
            product = next(
                (
                    p
                    for p in inventory.find_products(action.product_id)
                    if p.id == action.product_id
                ),
                None,
            )
            if product:
                action = self.commerce.phrase_grounded_response(
                    msg,
                    action,
                    product,
                    inventory.get_stock(product.id),
                    catalog=inventory.find_products(""),
                )  # type: ignore[attr-defined]

        log_entry = (
            f"[{utcnow().isoformat()}] [COMMERCE_NODE] Handled DM: "
            f"customer='{msg.customer_id}', channel='{msg.channel}', intent='{action.intent}', "
            f"escalate={action.escalate}, confidence={action.confidence}"
        )
        logger.info(log_entry)

        history = list(state.get("conversation_history", []))
        history.append(
            {
                "message_id": msg.message_id,
                "text": msg.text,
                "response": action.response_text,
                "intent": action.intent.value,
                "escalated": action.escalate,
            }
        )

        logs = list(state.get("log_trail", []))
        logs.append(log_entry)

        return {
            "incoming_message": msg,
            "action": action,
            "intent": action.intent,
            "escalated": action.escalate,
            "escalation_reason": action.escalation_reason,
            "conversation_history": history,
            "conversation_state": action.conversation_state,
            "log_trail": logs,
        }

    def _tools_node(self, state: SellerPilotState) -> dict[str, Any]:
        """Route new DMs through the commerce agent's bounded tool loop."""
        logs = list(state.get("log_trail", []))
        logs.append(f"[{utcnow().isoformat()}] [TOOLS_NODE] Starting bounded commerce tool flow")
        update = self._commerce_node({**state, "log_trail": logs})
        update_logs = list(update.get("log_trail", logs))
        update_logs.append(f"[{utcnow().isoformat()}] [TOOLS_NODE] Tool flow complete")
        update["log_trail"] = update_logs
        return update

    def _content_node(self, state: SellerPilotState) -> dict[str, Any]:
        """Node 3: Execute Content Agent with injected content service."""
        event = state["current_event"]
        payload = event.payload if event else {}

        # Resolve target product
        product = None
        if "product" in payload and isinstance(payload["product"], dict):
            product = Product(**payload["product"])
        elif "product_id" in payload:
            matches = self.inventory.find_products(payload["product_id"])  # type: ignore
            product = matches[0] if matches else None

        if not product:
            raise ValueError(
                "Content events must identify a product present in the connected catalog."
            )

        req = CaptionRequest(
            product=product,
            image_path=payload.get("image_path", product.image_path),
            extra_notes=payload.get("extra_notes"),
        )

        caption_result: CaptionResult = self.content.generate_caption(req)  # type: ignore

        log_entry = (
            f"[{utcnow().isoformat()}] [CONTENT_NODE] Generated caption for "
            f"product='{product.name}' (id='{product.id}'), hashtags={len(caption_result.hashtags)}"
        )
        logger.info(log_entry)

        logs = list(state.get("log_trail", []))
        logs.append(log_entry)

        return {
            "caption_request_product": product,
            "caption_result": caption_result,
            "log_trail": logs,
        }

    def _inventory_alert_node(self, state: SellerPilotState) -> dict[str, Any]:
        """Node 4: Handle low stock / inventory alert events."""
        event = state["current_event"]
        if self.inventory_agent is None:
            raise RuntimeError("Inventory agent is not initialized.")
        action = self.inventory_agent.handle_event(event)
        product_id = action.product_id
        stock: StockStatus | None = (
            self.inventory.get_stock(product_id) if product_id and self.inventory else None
        )
        alerts = self.inventory.get_alerts() if self.inventory else []
        is_critical = action.escalate

        log_entry = (
            f"[{utcnow().isoformat()}] [INVENTORY_ALERT_NODE] Processed alert for "
            f"product_id='{product_id}', critical={is_critical}, total_alerts={len(alerts)}"
        )
        logger.info(log_entry)

        logs = list(state.get("log_trail", []))
        logs.append(log_entry)

        return {
            "stock_status": stock,
            "inventory_alerts": alerts,
            "action": action,
            "escalated": is_critical,
            "escalation_reason": action.escalation_reason if is_critical else None,
            "log_trail": logs,
        }

    def _escalation_node(self, state: SellerPilotState) -> dict[str, Any]:
        """Node 5: Explicit human escalation handler recording supervisor ticket."""
        reason = state.get("escalation_reason", "Customer inquiry requires human assistance.")
        log_entry = (
            f"[{utcnow().isoformat()}] [ESCALATION_NODE] Routed to human supervisor: {reason}"
        )
        logger.warning(log_entry)

        logs = list(state.get("log_trail", []))
        logs.append(log_entry)

        return {
            "escalated": True,
            "log_trail": logs,
        }

    # ---------------------------------------------------------
    # Conditional Branching Logic
    # ---------------------------------------------------------

    def _route_event_condition(self, state: SellerPilotState) -> str:
        """Route to appropriate agent node based on event type."""
        event_type = state.get("event_type")
        if event_type == "new_dm":
            if settings.AGENT_MODE == "tools":
                return "tools"
            return "commerce"
        elif event_type == "new_product_photo":
            return "content"
        elif event_type == "low_stock":
            return "inventory_alert"
        return "end"

    def _route_commerce_condition(self, state: SellerPilotState) -> str:
        """Route to escalation node if commerce agent flagged human review."""
        if state.get("escalated", False):
            return "escalation"
        return "end"

    # ---------------------------------------------------------
    # Internal DAG Execution (Deterministic & Self-Contained)
    # ---------------------------------------------------------

    def _execute_internal_dag(self, state: SellerPilotState) -> SellerPilotState:
        """Executes the exact same multi-agent DAG without external graph dependencies."""
        current_state = dict(state)

        # 1. Router Node
        router_update = self._router_node(current_state)  # type: ignore
        current_state.update(router_update)

        # Route condition
        route = self._route_event_condition(current_state)  # type: ignore

        if route in {"commerce", "tools"}:
            # 2. Commerce Node
            commerce_update = (
                self._tools_node(current_state)
                if route == "tools"
                else self._commerce_node(current_state)
            )  # type: ignore
            current_state.update(commerce_update)

            # Check escalation condition
            if self._route_commerce_condition(current_state) == "escalation":  # type: ignore
                # 5. Escalation Node
                esc_update = self._escalation_node(current_state)  # type: ignore
                current_state.update(esc_update)

        elif route == "content":
            # 3. Content Node
            content_update = self._content_node(current_state)  # type: ignore
            current_state.update(content_update)

        elif route == "inventory_alert":
            # 4. Inventory Alert Node
            inv_update = self._inventory_alert_node(current_state)  # type: ignore
            current_state.update(inv_update)

        return current_state  # type: ignore
