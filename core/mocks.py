"""Mock Services with Realistic Handmade Jewellery Data.

Architectural Viva Notes:
1. Protocol Conformance: MockInventoryService and MockContentService implement
   InventoryService and ContentService protocols without coupling to Part B database models.
2. Parallel Development: Allows Part A agents, APIs, and workflows to be executed and tested
   completely independently before Part B builds SQLite models and routes.
"""

from core.time import utcnow
from typing import Any
from core.schemas import (
    BrandVoiceProfile,
    CaptionRequest,
    CaptionResult,
    InventoryAlert,
    Product,
    ProductVariant,
    StockStatus,
)

# Realistic catalog of 15 handmade jewellery pieces
SAMPLE_PRODUCTS: list[Product] = [
    Product(
        id="prod-101",
        name="Moonstone Wire-Wrapped Ring",
        price=1450.0,
        category="Rings",
        material="Sterling Silver & Rainbow Moonstone",
        description="Delicate sterling silver wire lovingly wrapped around an ethereal rainbow moonstone cabochon.",
        sizes=["6", "7", "8"],
        colors=["Silver Blue"],
        image_path="/images/moonstone_ring.jpg",
    ),
    Product(
        id="prod-102",
        name="Raw Emerald Pendant Necklace",
        price=2200.0,
        category="Necklaces",
        material="18k Gold Plated Brass & Raw Colombian Emerald",
        description="Organic uncut raw emerald electroplated in warm 18k gold on an adjustable chain.",
        sizes=["18 inch", "20 inch"],
        colors=["Gold Emerald"],
        image_path="/images/raw_emerald_necklace.jpg",
    ),
    Product(
        id="prod-103",
        name="Dainty Freshwater Pearl Choker",
        price=1850.0,
        category="Necklaces",
        material="Freshwater Pearls & 14k Gold Filled Clasp",
        description="Luminous natural baroque pearls hand-strung with high-tensile silk thread.",
        sizes=["14-16 inch adjustable"],
        colors=["Iridescent White"],
        image_path="/images/pearl_choker.jpg",
    ),
    Product(
        id="prod-104",
        name="Rose Gold Hammered Bangle",
        price=1600.0,
        category="Bracelets",
        material="Rose Gold Vermeil",
        description="Chic stacking bangle featuring subtle light-catching hand-hammered texture.",
        sizes=["Small", "Medium", "Large"],
        colors=["Rose Gold"],
        image_path="/images/rose_gold_bangle.jpg",
    ),
    Product(
        id="prod-105",
        name="Sunburst Labradorite Drops",
        price=1350.0,
        category="Earrings",
        material="Sterling Silver & Blue Flash Labradorite",
        description="Radiant teardrop labradorite earrings with dazzling peacock-blue flash.",
        sizes=["Standard"],
        colors=["Grey Blue Flash"],
        image_path="/images/labradorite_drops.jpg",
    ),
    Product(
        id="prod-106",
        name="Amethyst Cluster Studs",
        price=950.0,
        category="Earrings",
        material="925 Sterling Silver & Raw Uruguayan Amethyst",
        description="Dainty everyday raw crystal studs offering soothing amethyst energy.",
        sizes=["Standard"],
        colors=["Deep Violet"],
        image_path="/images/amethyst_studs.jpg",
    ),
    Product(
        id="prod-107",
        name="Turquoise Bohemian Cuff",
        price=2400.0,
        category="Bracelets",
        material="Oxidized Silver & Arizona Turquoise",
        description="Bold bohemian statement cuff featuring intricate tribal filigree.",
        sizes=["Adjustable"],
        colors=["Antique Silver & Turquoise"],
        image_path="/images/turquoise_cuff.jpg",
    ),
    Product(
        id="prod-108",
        name="Herringbone Chain Layering Necklace",
        price=1250.0,
        category="Necklaces",
        material="18k Gold PVD Coated Stainless Steel",
        description="Silky smooth waterproof liquid gold herringbone chain for everyday elegance.",
        sizes=["16 inch", "18 inch"],
        colors=["Classic Gold"],
        image_path="/images/herringbone_chain.jpg",
    ),
    Product(
        id="prod-109",
        name="Opal Solitaire Stacking Ring",
        price=1750.0,
        category="Rings",
        material="Solid 925 Silver & Australian Crystal Opal",
        description="Earthy iridescent crystal opal in a bezel setting made to stack seamlessly.",
        sizes=["5", "6", "7", "8"],
        colors=["Fire Opal Multicolor"],
        image_path="/images/opal_ring.jpg",
    ),
    Product(
        id="prod-110",
        name="Garnet Teardrop Dangle Earrings",
        price=1100.0,
        category="Earrings",
        material="Brass with 1 micron Gold & Bohemian Red Garnet",
        description="Deep crimson faceted garnets swaying on delicate ear wires.",
        sizes=["Standard"],
        colors=["Crimson Red"],
        image_path="/images/garnet_earrings.jpg",
    ),
    Product(
        id="prod-111",
        name="Lapis Lazuli Signet Ring",
        price=1950.0,
        category="Rings",
        material="925 Sterling Silver & Afghan Lapis Lazuli",
        description="Solid unisex silver signet ring set with royal blue golden-speckled lapis lazuli.",
        sizes=["7", "8", "9", "10"],
        colors=["Cobalt Gold Flecked"],
        image_path="/images/lapis_signet.jpg",
    ),
    Product(
        id="prod-112",
        name="Citrine Sunshine Charm Bracelet",
        price=1500.0,
        category="Bracelets",
        material="14k Gold Filled Chain & Brazilian Golden Citrine",
        description="Dainty links adorned with faceted golden citrine briolettes.",
        sizes=["6.5-7.5 inch"],
        colors=["Golden Honey"],
        image_path="/images/citrine_bracelet.jpg",
    ),
    Product(
        id="prod-113",
        name="Moss Agate Botanical Ring",
        price=1650.0,
        category="Rings",
        material="Sterling Silver & Forest Moss Agate",
        description="Kite-cut natural moss agate reflecting verdant evergreen landscapes.",
        sizes=["6", "7", "8"],
        colors=["Emerald Moss"],
        image_path="/images/moss_agate_ring.jpg",
    ),
    Product(
        id="prod-114",
        name="Black Onyx Geometric Threader Earrings",
        price=1200.0,
        category="Earrings",
        material="Sterling Silver & Black Onyx",
        description="Modern minimalist threaders with faceted natural black onyx cubes.",
        sizes=["Long Threader"],
        colors=["Jet Black"],
        image_path="/images/onyx_threaders.jpg",
    ),
    Product(
        id="prod-115",
        name="Carnelian Statement Collar Necklace",
        price=2800.0,
        category="Necklaces",
        material="18k Gold Plated Brass & Madagascar Carnelian",
        description="Rich fiery carnelian stones handcrafted into a stunning collarpiece.",
        sizes=["16 inch"],
        colors=["Burnt Amber"],
        image_path="/images/carnelian_collar.jpg",
    ),
]

# Initial inventory levels matching product list
INITIAL_STOCK: dict[str, StockStatus] = {
    "prod-101": StockStatus(product_id="prod-101", quantity=8, in_stock=True, low_stock=False, posted_on_instagram=True),
    "prod-102": StockStatus(product_id="prod-102", quantity=3, in_stock=True, low_stock=True, posted_on_instagram=True),
    "prod-103": StockStatus(product_id="prod-103", quantity=0, in_stock=False, low_stock=True, posted_on_instagram=True),  # Out of stock & posted on IG!
    "prod-104": StockStatus(product_id="prod-104", quantity=12, in_stock=True, low_stock=False, posted_on_instagram=False),
    "prod-105": StockStatus(product_id="prod-105", quantity=5, in_stock=True, low_stock=False, posted_on_instagram=True),
    "prod-106": StockStatus(product_id="prod-106", quantity=15, in_stock=True, low_stock=False, posted_on_instagram=False),
    "prod-107": StockStatus(product_id="prod-107", quantity=2, in_stock=True, low_stock=True, posted_on_instagram=True),
    "prod-108": StockStatus(product_id="prod-108", quantity=20, in_stock=True, low_stock=False, posted_on_instagram=True),
    "prod-109": StockStatus(product_id="prod-109", quantity=4, in_stock=True, low_stock=True, posted_on_instagram=True),
    "prod-110": StockStatus(product_id="prod-110", quantity=9, in_stock=True, low_stock=False, posted_on_instagram=False),
    "prod-111": StockStatus(product_id="prod-111", quantity=6, in_stock=True, low_stock=False, posted_on_instagram=True),
    "prod-112": StockStatus(product_id="prod-112", quantity=0, in_stock=False, low_stock=True, posted_on_instagram=False),
    "prod-113": StockStatus(product_id="prod-113", quantity=7, in_stock=True, low_stock=False, posted_on_instagram=True),
    "prod-114": StockStatus(product_id="prod-114", quantity=11, in_stock=True, low_stock=False, posted_on_instagram=False),
    "prod-115": StockStatus(product_id="prod-115", quantity=1, in_stock=True, low_stock=True, posted_on_instagram=True),
}

DEFAULT_BRAND_VOICE = BrandVoiceProfile(
    tone_descriptors=["warm", "clear", "approachable", "modern", "customer-first"],
    emoji_style="light and optional (✨, 🌿)",
    sample_captions=[
        "A closer look at a customer favorite. Explore the details and find the right fit for you. ✨",
        "Thoughtful details, made for everyday use. See the product page for specifications. 🌿",
        "Meet the latest addition to the collection. Discover its details and available options.",
    ],
    hashtags=["#D2C", "#ShopSmall", "#ProductStory", "#MadeForEveryday"],
)


class MockInventoryService:
    """In-memory Mock Inventory Service conforming strictly to InventoryService protocol."""

    def __init__(self, products: list[Product] | None = None, stock: dict[str, StockStatus] | None = None):
        self._products: dict[str, Product] = {p.id: p for p in (products or SAMPLE_PRODUCTS)}
        self._stock: dict[str, StockStatus] = dict(stock or INITIAL_STOCK)
        self._alerts: list[InventoryAlert] = [
            InventoryAlert(
                product_id="prod-103",
                type="posted_but_out_of_stock",
                message="Dainty Freshwater Pearl Choker is featured in active Instagram reels but is out of stock (qty: 0).",
                created_at=utcnow(),
            ),
            InventoryAlert(
                product_id="prod-115",
                type="low_stock",
                message="Carnelian Statement Collar Necklace has only 1 piece remaining in studio.",
                created_at=utcnow(),
            ),
        ]

    def get_stock(
        self,
        product_id: str,
        *,
        variant_id: str | None = None,
        size: str | None = None,
        color: str | None = None,
    ) -> StockStatus | None:
        status = self._stock.get(product_id)
        if not status:
            return None
        if variant_id or size or color:
            return StockStatus(
                product_id=product_id,
                quantity=status.quantity,
                in_stock=status.in_stock,
                low_stock=status.low_stock,
                posted_on_instagram=status.posted_on_instagram,
                variant_id=variant_id,
                size=size,
                color=color,
            )
        return status

    def find_products(self, query: str) -> list[Product]:
        query_lower = query.lower().strip()
        if not query_lower:
            return list(self._products.values())

        keywords = [kw for kw in query_lower.split() if len(kw) > 1]
        scored_results: list[tuple[float, Product]] = []

        for p in self._products.values():
            id_lower = p.id.lower()
            name_lower = p.name.lower()
            category_lower = p.category.lower()
            material_lower = p.material.lower()
            desc_lower = p.description.lower()
            colors_lower = " ".join(p.colors).lower()
            all_text = f"{id_lower} {name_lower} {category_lower} {material_lower} {desc_lower} {colors_lower}"

            # Calculate relevance score
            score = 0.0
            if id_lower == query_lower:
                score += 100.0  # Exact product ID match
            elif query_lower in name_lower:
                score += 50.0  # Exact phrase match in name
            for kw in keywords:
                if kw in name_lower:
                    score += 10.0
                elif kw in category_lower:
                    score += 5.0
                elif kw in material_lower:
                    score += 2.0
                elif kw in all_text:
                    score += 1.0

            if score > 0.0:
                scored_results.append((score, p))

        # Sort by relevance score descending
        scored_results.sort(key=lambda x: x[0], reverse=True)
        return [p for _, p in scored_results]

    def find_variants(self, product_id: str) -> list[ProductVariant]:
        product = self._products.get(product_id)
        if not product:
            return []
        if product.variants:
            return list(product.variants)
        variants = []
        status = self._stock.get(product_id)
        stock_qty = status.quantity if status else 0
        for i, s in enumerate(product.sizes or ["Default"]):
            v_id = f"{product_id}-v{i+1}"
            variants.append(
                ProductVariant(
                    id=v_id,
                    product_id=product_id,
                    title=f"{product.name} - {s}",
                    sku=f"SKU-{product_id}-{s.replace(' ', '')}",
                    price=product.price,
                    size=s if s != "Default" else None,
                    color=product.colors[0] if product.colors else None,
                    quantity=stock_qty,
                    external_variant_id=f"ext-{v_id}",
                )
            )
        return variants

    def reserve(
        self,
        product_id: str,
        qty: int,
        *,
        variant_id: str | None = None,
        size: str | None = None,
        color: str | None = None,
    ) -> bool:
        status = self._stock.get(product_id)
        if not status or not status.in_stock or status.quantity < qty:
            return False

        new_qty = status.quantity - qty
        self._stock[product_id] = StockStatus(
            product_id=product_id,
            quantity=new_qty,
            in_stock=new_qty > 0,
            low_stock=new_qty <= 3,
            posted_on_instagram=status.posted_on_instagram,
            variant_id=variant_id,
            size=size,
            color=color,
        )

        if new_qty <= 0 and status.posted_on_instagram:
            self._alerts.append(
                InventoryAlert(
                    product_id=product_id,
                    type="posted_but_out_of_stock",
                    message=f"Product {product_id} just ran out of stock but is active on Instagram.",
                    created_at=utcnow(),
                )
            )
        elif new_qty <= 3:
            self._alerts.append(
                InventoryAlert(
                    product_id=product_id,
                    type="low_stock",
                    message=f"Product {product_id} is down to {new_qty} units.",
                    created_at=utcnow(),
                )
            )
        return True

    def get_alerts(self) -> list[InventoryAlert]:
        return list(self._alerts)

    def adjust_stock(
        self,
        product_id: str,
        quantity_delta: int,
        reason: str = "",
        *,
        variant_id: str | None = None,
    ) -> tuple[bool, StockStatus | None, int, str | None]:
        current = self._stock.get(product_id)
        if not current:
            return False, None, 0, f"Product '{product_id}' not found."
        previous = current.quantity
        updated = previous + quantity_delta
        if updated < 0 or quantity_delta == 0:
            return False, current, previous, "Adjustment would produce invalid stock."
        new_status = StockStatus(
            product_id=product_id,
            quantity=updated,
            in_stock=updated > 0,
            low_stock=0 < updated <= 3,
            posted_on_instagram=current.posted_on_instagram,
            variant_id=variant_id,
        )
        self._stock[product_id] = new_status
        return True, new_status, previous, None

    def create_order(self, order_data: dict[str, Any]) -> dict[str, Any]:
        """Simulate creating an order back into the store."""
        ext_order_id = f"mock-order-{utcnow().strftime('%Y%m%d%H%M%S')}"
        return {
            "order_id": ext_order_id,
            "status": "created",
            "source": "mock",
            "line_items": order_data.get("line_items", []),
            "total_price": order_data.get("total_price", 0.0),
        }

    def reconcile_catalog(self) -> dict[str, Any]:
        """Simulate catalog sync."""
        return {
            "reconciled": True,
            "products_synced": len(self._products),
            "variants_synced": sum(len(self.find_variants(p.id)) for p in self._products.values()),
        }

    def get_all_products_with_stock(self) -> list[dict]:
        results = []
        for product in self._products.values():
            stock = self.get_stock(product.id)
            if stock:
                results.append({**product.model_dump(), "product_id": product.id,
                    "quantity": stock.quantity, "in_stock": stock.in_stock,
                    "low_stock": stock.low_stock, "posted_on_instagram": stock.posted_on_instagram,
                    "alert_status": "low_stock" if stock.low_stock else None})
        return results


class MockContentService:
    """In-memory Mock Content Service conforming strictly to ContentService protocol."""

    def __init__(self, brand_voice: BrandVoiceProfile | None = None):
        self.brand_voice = brand_voice or DEFAULT_BRAND_VOICE

    def generate_caption(self, req: CaptionRequest) -> CaptionResult:
        p = req.product
        extra = f" {req.extra_notes}" if req.extra_notes else ""
        caption = (
            f"Meet {p.name}. {p.description}{extra} "
            "Explore the product details and available options."
        )
        hashtags = [
            f"#{p.category.replace(' ', '')}",
            "#D2C",
            "#ProductStory",
            "#ShopSmall",
            "#MadeForEveryday",
        ]
        return CaptionResult(
            caption=caption,
            hashtags=hashtags,
            voice_match_notes="Generic test-only D2C copy based on the supplied product record.",
        )
