"""Tap-to-use menu for the Telegram bot.

Customers were expected to type every request - "do you have X", "is it in stock",
"talk to a person" - which is slow on a phone and easy to get wrong. This module
builds the two menus Telegram bots normally offer:

* the command list behind the ☰ button (``BOT_COMMANDS``, registered with
  setMyCommands when the seller connects their bot), and
* inline keyboards: a main menu and the catalog, stock, order and help screens
  behind it.

Every screen is built from the tenant's own catalog and orders, so the bot never
offers something the seller does not sell. Callback payloads stay well inside
Telegram's 64-byte limit: ``menu:<screen>``, ``product:<id>``, ``stock:<id>``.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from db.conversation_models import OrderORM
from db.inventory_models import InventoryItemORM, ProductORM

# Commands shown in Telegram's ☰ menu button and in the "/" autocomplete list.
BOT_COMMANDS: list[dict[str, str]] = [
    {"command": "start", "description": "Open the main menu"},
    {"command": "menu", "description": "Show what I can help with"},
    {"command": "catalog", "description": "Browse products"},
    {"command": "stock", "description": "Check what is in stock"},
    {"command": "orders", "description": "Track my order"},
    {"command": "support", "description": "Talk to a person"},
    {"command": "help", "description": "How to use this bot"},
]

# Typed commands and plain words that open a menu screen, so a customer who types
# "menu" gets the same place as one who taps the button.
COMMAND_SCREENS: dict[str, str] = {
    "/menu": "menu:main",
    "/catalog": "menu:catalog",
    "/products": "menu:catalog",
    "/stock": "menu:stock",
    "/orders": "menu:orders",
    "/order": "menu:orders",
    "/support": "escalate_human",
    "/help": "menu:help",
    "menu": "menu:main",
    "main menu": "menu:main",
    "show menu": "menu:main",
}

MENU_PREFIXES = ("menu:", "product:", "stock:")

# How many catalog buttons one screen shows before it asks the customer to narrow down.
MAX_MENU_PRODUCTS = 8


def resolve_command(text: str) -> str | None:
    """Map a typed command or menu word to its callback, or None if it is neither."""
    cleaned = text.strip().lower()
    cleaned = cleaned.split("@", 1)[0] if cleaned.startswith("/") else cleaned
    return COMMAND_SCREENS.get(cleaned)


def main_menu_buttons() -> list[dict[str, str]]:
    """The buttons every screen can return to."""
    return [
        {"text": "🛍 Browse products", "callback_data": "menu:catalog"},
        {"text": "📦 Check stock", "callback_data": "menu:stock"},
        {"text": "🚚 Track my order", "callback_data": "menu:orders"},
        {"text": "💬 Talk to a person", "callback_data": "escalate_human"},
        {"text": "❓ Help", "callback_data": "menu:help"},
    ]


def main_menu_text(store_name: str) -> str:
    return (
        f"How can I help you at {store_name}?\n\n"
        "Pick an option below, or just type what you're looking for."
    )


def _back_button() -> dict[str, str]:
    return {"text": "⬅️ Back to menu", "callback_data": "menu:main"}


def _active_products(db: Session) -> list[ProductORM]:
    return (
        db.query(ProductORM)
        .filter(ProductORM.is_active.is_(True))
        .order_by(ProductORM.name)
        .limit(MAX_MENU_PRODUCTS)
        .all()
    )


def _stock_quantity(db: Session, product_id: str) -> int:
    item = db.query(InventoryItemORM).filter_by(product_id=product_id).first()
    return int(item.quantity) if item else 0


def _stock_phrase(db: Session, product: ProductORM) -> str:
    quantity = _stock_quantity(db, product.id)
    if quantity <= 0:
        return "sold out right now"
    item = db.query(InventoryItemORM).filter_by(product_id=product.id).first()
    threshold = int(item.low_stock_threshold) if item else 3
    if quantity <= threshold:
        return f"only {quantity} left"
    return f"{quantity} in stock"


def _product_button(product: ProductORM, prefix: str) -> dict[str, str]:
    label = product.name if len(product.name) <= 34 else f"{product.name[:31]}..."
    return {"text": label, "callback_data": f"{prefix}:{product.id}"}


def build_menu_screen(
    data: str,
    db: Session,
    state: dict[str, Any],
    store_name: str,
    customer_hash: str,
) -> tuple[str, list[dict[str, str]]]:
    """Return the reply text and buttons for one menu callback.

    ``state`` is updated in place when a screen selects a product, so a later
    "Confirm order" tap acts on the piece the customer was just looking at.
    """
    if data in {"menu:main", "menu:start"}:
        return main_menu_text(store_name), main_menu_buttons()

    if data == "menu:help":
        text = (
            "Here's what I can do:\n\n"
            "🛍 Browse products - see what's in the collection, with prices.\n"
            "📦 Check stock - find out if a piece is available right now.\n"
            "🚚 Track my order - the status of your most recent order.\n"
            "💬 Talk to a person - hand this chat to the team.\n\n"
            "You can also type what you want: \"price of the moonstone ring\", "
            "\"is the pearl choker available\", or an order ID like SP-1234."
        )
        return text, [_back_button()]

    if data in {"menu:catalog", "menu:stock"}:
        products = _active_products(db)
        if not products:
            return (
                "This store hasn't listed any products yet. "
                "I've let the team know you're interested.",
                [{"text": "💬 Talk to a person", "callback_data": "escalate_human"}],
            )
        is_stock_screen = data == "menu:stock"
        heading = (
            "Which piece would you like me to check?"
            if is_stock_screen
            else f"Here's what {store_name} has right now - tap a piece for details:"
        )
        prefix = "stock" if is_stock_screen else "product"
        buttons = [_product_button(p, prefix) for p in products]
        buttons.append(_back_button())
        return heading, buttons

    if data == "menu:orders":
        order = (
            db.query(OrderORM)
            .filter(OrderORM.customer_id_hash == customer_hash)
            .order_by(OrderORM.created_at.desc())
            .first()
        )
        if not order:
            return (
                "I couldn't find an order placed from this chat yet. "
                "If you ordered another way, send me the order ID (it looks like SP-1234).",
                [{"text": "🛍 Browse products", "callback_data": "menu:catalog"}, _back_button()],
            )
        text = (
            f"Your most recent order:\n\n"
            f"{order.product_name} x{order.quantity}\n"
            f"Order ID: {order.order_id}\n"
            f"Status: {order.status.replace('_', ' ')}"
        )
        buttons: list[dict[str, str]] = []
        if order.payment_url and order.status in {"pending_payment", "awaiting_payment"}:
            text += "\n\nYour payment link is still open."
        buttons.append({"text": "💬 Ask about this order", "callback_data": "escalate_human"})
        buttons.append(_back_button())
        return text, buttons

    if data.startswith("product:") or data.startswith("stock:"):
        product_id = data.split(":", 1)[1]
        product = db.query(ProductORM).filter_by(id=product_id).first()
        if not product or not product.is_active:
            return (
                "That piece isn't in the collection any more. Here's what is:",
                [_product_button(p, "product") for p in _active_products(db)] + [_back_button()],
            )

        state["active_product_id"] = product.id
        availability = _stock_phrase(db, product)
        in_stock = not availability.startswith("sold out")

        if data.startswith("stock:"):
            text = f"{product.name} is {availability}, priced at ₹{product.price:,.0f}."
        else:
            text = (
                f"{product.name}\n"
                f"₹{product.price:,.0f} - {availability}\n"
                f"{product.material}\n\n"
                f"{product.description}"
            )
            if product.sizes:
                text += f"\n\nSizes: {', '.join(product.sizes)}"

        buttons = []
        if in_stock:
            if product.sizes:
                buttons.extend({"text": f"Size {s}", "callback_data": f"size:{s}"} for s in product.sizes)
            buttons.append({"text": "✅ Order this", "callback_data": "confirm_order"})
        else:
            buttons.append({"text": "💬 Ask about restocking", "callback_data": "escalate_human"})
        buttons.append({"text": "🛍 See other pieces", "callback_data": "menu:catalog"})
        buttons.append(_back_button())
        return text, buttons

    return main_menu_text(store_name), main_menu_buttons()
