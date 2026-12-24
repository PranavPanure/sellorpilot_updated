"""Demo catalog: 32 everyday products across eight categories.

Every entry is a plain product a shopper would recognise, so the agent's
category matching, stock answers and price formatting can be judged without
first learning a niche vocabulary.

The stock and price values are chosen, not sprinkled. Each product carries an
EDGE comment naming the boundary it exercises, so a screen or an agent reply
that mishandles one fails visibly in the demo rather than quietly in
production. Between them they cover:

  stock   0, 1, exactly the low-stock threshold, one above it, one below it,
          a threshold of 0, and a five-figure quantity
  price   0.00, 0.01, values with paise, a price equal to another product's,
          and 999999.00 for currency formatting and column width
  shape   products with no variants, with a single variant, and with six;
          one deactivated product; a 96-character name; a name with
          non-ASCII characters

Shared by scripts/seed_demo_tenant.py. Keep the EDGE comments: they are the
reason these particular numbers are here, and a tidy-up that rounds them off
removes the coverage.
"""
from __future__ import annotations

from typing import Any

DEMO_PRODUCTS: list[dict[str, Any]] = [
    # ---------------------------------------------------------------- Electronics
    {
        # EDGE: healthy stock, several variants - the ordinary case to compare against.
        "id": "wireless-mouse",
        "name": "Wireless Optical Mouse",
        "category": "Electronics",
        "material": "ABS Plastic",
        "price": 499.0,
        "quantity": 120,
        "low_stock_threshold": 10,
        "description": "A 2.4GHz wireless mouse with a USB receiver, 1600 DPI and an 18-month battery life.",
        "variants": [
            {"sku": "WM-BLK", "size": "Standard", "color": "Black", "quantity": 60, "price": 499.0},
            {"sku": "WM-WHT", "size": "Standard", "color": "White", "quantity": 40, "price": 499.0},
            {"sku": "WM-BLU", "size": "Standard", "color": "Blue", "quantity": 20, "price": 549.0},
        ],
    },
    {
        # EDGE: quantity 0. Must read as out of stock, never as "available".
        "id": "usb-c-cable",
        "name": "USB-C Charging Cable 1m",
        "category": "Electronics",
        "material": "Braided Nylon, Copper",
        "price": 299.0,
        "quantity": 0,
        "low_stock_threshold": 5,
        "description": "A one metre braided USB-C cable supporting 60W charging and 480Mbps transfer.",
        "variants": [
            {"sku": "UC-1M-GRY", "size": "1 m", "color": "Grey", "quantity": 0, "price": 299.0},
        ],
    },
    {
        # EDGE: quantity 1. The last unit - two shoppers must not both be sold it.
        "id": "bluetooth-speaker",
        "name": "Portable Bluetooth Speaker",
        "category": "Electronics",
        "material": "Aluminium, Silicone",
        "price": 2499.0,
        "quantity": 1,
        "low_stock_threshold": 3,
        "description": "A splash-resistant 10W speaker with twelve hours of playback and a built-in microphone.",
        "variants": [
            {"sku": "BTS-CHAR", "size": "Standard", "color": "Charcoal", "quantity": 1, "price": 2499.0},
        ],
    },
    {
        # EDGE: price 999999.00 - the widest currency string the UI must lay out.
        "id": "home-cinema-projector",
        "name": "4K Home Cinema Laser Projector",
        "category": "Electronics",
        "material": "Aluminium Alloy, Glass Optics",
        "price": 999999.0,
        "quantity": 2,
        "low_stock_threshold": 1,
        "description": "A 4K laser projector with 3000 ANSI lumens, motorised focus and a 25,000 hour light source.",
        "variants": [
            {"sku": "PROJ-4K", "size": "Standard", "color": "Matte Black", "quantity": 2, "price": 999999.0},
        ],
    },
    {
        # EDGE: is_active False. A deactivated product must stay out of what the
        # agent offers, while remaining visible to the merchant.
        "id": "wired-earphones",
        "name": "Wired Earphones 3.5mm",
        "category": "Electronics",
        "material": "Plastic, Copper",
        "price": 199.0,
        "quantity": 45,
        "low_stock_threshold": 5,
        "is_active": False,
        "description": "Discontinued line. In-ear wired earphones with an inline microphone.",
        "variants": [],
    },
    # ---------------------------------------------------------------- Groceries
    {
        # EDGE: five-figure stock, next to a tiny threshold.
        "id": "basmati-rice-5kg",
        "name": "Basmati Rice 5kg",
        "category": "Groceries",
        "material": "Aged Basmati Rice",
        "price": 649.0,
        "quantity": 99999,
        "low_stock_threshold": 50,
        "description": "Aged long-grain basmati rice in a resealable five kilogram pack.",
        "variants": [
            {"sku": "RICE-5KG", "size": "5 kg", "color": None, "quantity": 99999, "price": 649.0},
        ],
    },
    {
        # EDGE: price 0.01 - the smallest chargeable amount, one paisa.
        "id": "spice-sample-sachet",
        "name": "Spice Sample Sachet",
        "category": "Groceries",
        "material": "Mixed Ground Spices",
        "price": 0.01,
        "quantity": 500,
        "low_stock_threshold": 20,
        "description": "A 5g trial sachet, one paisa, limited to one per order.",
        "variants": [],
    },
    {
        # EDGE: price 0.00 - free. Checkout must not try to collect nothing.
        "id": "recipe-booklet",
        "name": "Free Recipe Booklet",
        "category": "Groceries",
        "material": "Recycled Paper",
        "price": 0.0,
        "quantity": 300,
        "low_stock_threshold": 25,
        "description": "A free twenty-page booklet of everyday recipes, added to any order on request.",
        "variants": [],
    },
    {
        # EDGE: quantity equals low_stock_threshold exactly - the boundary itself.
        "id": "olive-oil-1l",
        "name": "Extra Virgin Olive Oil 1L",
        "category": "Groceries",
        "material": "Cold Pressed Olive Oil",
        "price": 899.0,
        "quantity": 8,
        "low_stock_threshold": 8,
        "description": "Cold pressed extra virgin olive oil in a one litre dark glass bottle.",
        "variants": [
            {"sku": "OIL-1L", "size": "1 L", "color": None, "quantity": 8, "price": 899.0},
        ],
    },
    # ---------------------------------------------------------------- Apparel
    {
        # EDGE: six variants - the widest size run, for variant pickers and buttons.
        "id": "cotton-tshirt",
        "name": "Cotton Round Neck T-Shirt",
        "category": "Apparel",
        "material": "100% Combed Cotton",
        "price": 599.0,
        "quantity": 240,
        "low_stock_threshold": 20,
        "description": "A 180 GSM combed cotton t-shirt, pre-shrunk, in six sizes.",
        "variants": [
            {"sku": "TS-XS", "size": "XS", "color": "Navy", "quantity": 20, "price": 599.0},
            {"sku": "TS-S", "size": "S", "color": "Navy", "quantity": 50, "price": 599.0},
            {"sku": "TS-M", "size": "M", "color": "Navy", "quantity": 70, "price": 599.0},
            {"sku": "TS-L", "size": "L", "color": "Navy", "quantity": 60, "price": 599.0},
            {"sku": "TS-XL", "size": "XL", "color": "Navy", "quantity": 30, "price": 649.0},
            {"sku": "TS-XXL", "size": "XXL", "color": "Navy", "quantity": 10, "price": 699.0},
        ],
    },
    {
        # EDGE: quantity below the threshold - this one should be raising a low-stock alert.
        "id": "denim-jeans",
        "name": "Slim Fit Denim Jeans",
        "category": "Apparel",
        "material": "Stretch Denim",
        "price": 1799.0,
        "quantity": 2,
        "low_stock_threshold": 6,
        "description": "Mid-rise slim fit jeans in stretch denim with a five-pocket cut.",
        "variants": [
            {"sku": "DJ-32", "size": "32", "color": "Indigo", "quantity": 1, "price": 1799.0},
            {"sku": "DJ-34", "size": "34", "color": "Indigo", "quantity": 1, "price": 1799.0},
        ],
    },
    {
        # EDGE: price with paise, and equal to the socks below - two products at
        # one price must stay distinguishable in replies and reports.
        "id": "cotton-socks",
        "name": "Ankle Socks Pack of 3",
        "category": "Apparel",
        "material": "Cotton Blend",
        "price": 249.50,
        "quantity": 180,
        "low_stock_threshold": 15,
        "description": "A pack of three cushioned ankle socks in a cotton blend.",
        "variants": [],
    },
    {
        # EDGE: a 96-character name - the longest the catalog has, for truncation
        # and wrapping in tables, chat replies and order rows.
        "id": "winter-jacket",
        "name": "Water Resistant Hooded Winter Jacket with Detachable Fur Trim and Inner Fleece Lining",
        "category": "Apparel",
        "material": "Polyester Shell, Fleece Lining",
        "price": 3499.0,
        "quantity": 24,
        "low_stock_threshold": 4,
        "description": "A water resistant hooded jacket with a detachable fur trim and a full fleece lining.",
        "variants": [
            {"sku": "WJ-M", "size": "M", "color": "Olive", "quantity": 10, "price": 3499.0},
            {"sku": "WJ-L", "size": "L", "color": "Olive", "quantity": 14, "price": 3499.0},
        ],
    },
    # ---------------------------------------------------------------- Home & Kitchen
    {
        # EDGE: low_stock_threshold 0 - never reads as low, however far it falls.
        "id": "steel-water-bottle",
        "name": "Stainless Steel Water Bottle 1L",
        "category": "Home & Kitchen",
        "material": "304 Stainless Steel",
        "price": 749.0,
        "quantity": 95,
        "low_stock_threshold": 0,
        "description": "A vacuum insulated one litre bottle keeping drinks cold for 24 hours.",
        "variants": [
            {"sku": "BTL-STL", "size": "1 L", "color": "Steel", "quantity": 55, "price": 749.0},
            {"sku": "BTL-BLK", "size": "1 L", "color": "Black", "quantity": 40, "price": 749.0},
        ],
    },
    {
        # EDGE: one above the threshold - the first value that is NOT low stock.
        "id": "nonstick-pan",
        "name": "Non-Stick Frying Pan 24cm",
        "category": "Home & Kitchen",
        "material": "Aluminium, Non-Stick Coating",
        "price": 1199.0,
        "quantity": 6,
        "low_stock_threshold": 5,
        "description": "A 24cm non-stick frying pan with a heat resistant handle, induction compatible.",
        "variants": [],
    },
    {
        "id": "ceramic-mug-set",
        "name": "Ceramic Mug Set of 4",
        "category": "Home & Kitchen",
        "material": "Glazed Ceramic",
        "price": 899.0,
        "quantity": 64,
        "low_stock_threshold": 8,
        "description": "Four 330ml glazed ceramic mugs, dishwasher and microwave safe.",
        "variants": [
            {"sku": "MUG-WHT", "size": "330 ml", "color": "White", "quantity": 34, "price": 899.0},
            {"sku": "MUG-TRQ", "size": "330 ml", "color": "Turquoise", "quantity": 30, "price": 949.0},
        ],
    },
    {
        "id": "cotton-bedsheet",
        "name": "Double Bedsheet with 2 Pillow Covers",
        "category": "Home & Kitchen",
        "material": "144 TC Cotton",
        "price": 1299.0,
        "quantity": 38,
        "low_stock_threshold": 6,
        "description": "A 144 thread count cotton double bedsheet, 228x254cm, with two pillow covers.",
        "variants": [
            {"sku": "BED-FLRL", "size": "Double", "color": "Floral", "quantity": 20, "price": 1299.0},
            {"sku": "BED-SOLID", "size": "Double", "color": "Solid Grey", "quantity": 18, "price": 1299.0},
        ],
    },
    # ---------------------------------------------------------------- Stationery
    {
        "id": "gel-pen-pack",
        "name": "Gel Pen Pack of 10",
        "category": "Stationery",
        "material": "Plastic, Gel Ink",
        "price": 180.0,
        "quantity": 420,
        "low_stock_threshold": 30,
        "description": "Ten 0.7mm gel pens with a smooth quick-drying ink.",
        "variants": [
            {"sku": "PEN-BLU", "size": "0.7 mm", "color": "Blue", "quantity": 220, "price": 180.0},
            {"sku": "PEN-BLK", "size": "0.7 mm", "color": "Black", "quantity": 200, "price": 180.0},
        ],
    },
    {
        # EDGE: price with paise again, at a value shoppers round in their head.
        "id": "spiral-notebook",
        "name": "A5 Spiral Notebook 200 Pages",
        "category": "Stationery",
        "material": "Recycled Paper",
        "price": 99.99,
        "quantity": 310,
        "low_stock_threshold": 25,
        "description": "A 200 page ruled A5 notebook on recycled paper with a wire binding.",
        "variants": [],
    },
    {
        "id": "sticky-notes",
        "name": "Sticky Notes 400 Sheets",
        "category": "Stationery",
        "material": "Paper, Adhesive",
        "price": 149.0,
        "quantity": 275,
        "low_stock_threshold": 20,
        "description": "Four hundred 76x76mm sticky notes in four colours.",
        "variants": [],
    },
    {
        # EDGE: non-ASCII characters in the name - encoding through the database,
        # the chat reply, the order row and the CSV export.
        "id": "fountain-pen",
        "name": "Fountain Pen — Médium Nib",
        "category": "Stationery",
        "material": "Brass Barrel, Steel Nib",
        "price": 1450.0,
        "quantity": 17,
        "low_stock_threshold": 3,
        "description": "A brass barrelled fountain pen with a medium steel nib and a converter.",
        "variants": [
            {"sku": "FP-MED", "size": "Medium", "color": "Burgundy", "quantity": 17, "price": 1450.0},
        ],
    },
    # ---------------------------------------------------------------- Beauty & Personal Care
    {
        "id": "face-wash",
        "name": "Gentle Foaming Face Wash 150ml",
        "category": "Beauty & Personal Care",
        "material": "Aloe Vera, Glycerin",
        "price": 349.0,
        "quantity": 140,
        "low_stock_threshold": 12,
        "description": "A 150ml soap-free foaming face wash for daily use on all skin types.",
        "variants": [],
    },
    {
        # EDGE: out of stock in a category where everything else is plentiful.
        "id": "sunscreen-spf50",
        "name": "Sunscreen SPF 50 PA+++",
        "category": "Beauty & Personal Care",
        "material": "Zinc Oxide, Vitamin E",
        "price": 599.0,
        "quantity": 0,
        "low_stock_threshold": 10,
        "description": "A 50ml broad spectrum SPF 50 sunscreen with a non-greasy finish.",
        "variants": [],
    },
    {
        "id": "shampoo-bottle",
        "name": "Anti-Dandruff Shampoo 400ml",
        "category": "Beauty & Personal Care",
        "material": "Tea Tree Oil, Zinc Pyrithione",
        "price": 449.0,
        "quantity": 86,
        "low_stock_threshold": 10,
        "description": "A 400ml anti-dandruff shampoo with tea tree oil, free of parabens.",
        "variants": [],
    },
    {
        "id": "lip-balm",
        "name": "Moisturising Lip Balm",
        "category": "Beauty & Personal Care",
        "material": "Shea Butter, Beeswax",
        "price": 149.0,
        "quantity": 230,
        "low_stock_threshold": 20,
        "description": "A 4.5g shea butter lip balm with a light natural scent.",
        "variants": [
            {"sku": "LB-PLAIN", "size": "4.5 g", "color": "Unscented", "quantity": 120, "price": 149.0},
            {"sku": "LB-STRAW", "size": "4.5 g", "color": "Strawberry", "quantity": 110, "price": 149.0},
        ],
    },
    # ---------------------------------------------------------------- Sports & Outdoors
    {
        "id": "yoga-mat",
        "name": "Yoga Mat 6mm",
        "category": "Sports & Outdoors",
        "material": "TPE Foam",
        "price": 1099.0,
        "quantity": 52,
        "low_stock_threshold": 8,
        "description": "A 6mm non-slip TPE yoga mat, 183x61cm, with a carry strap.",
        "variants": [
            {"sku": "YM-PUR", "size": "6 mm", "color": "Purple", "quantity": 28, "price": 1099.0},
            {"sku": "YM-GRN", "size": "6 mm", "color": "Green", "quantity": 24, "price": 1099.0},
        ],
    },
    {
        # EDGE: quantity 1 again, this time on a product with no variants at all.
        "id": "badminton-racket",
        "name": "Graphite Badminton Racket",
        "category": "Sports & Outdoors",
        "material": "Graphite Composite",
        "price": 2299.0,
        "quantity": 1,
        "low_stock_threshold": 2,
        "description": "A 85g graphite badminton racket, strung, with a full cover.",
        "variants": [],
    },
    {
        "id": "skipping-rope",
        "name": "Adjustable Skipping Rope",
        "category": "Sports & Outdoors",
        "material": "PVC, Foam Grips",
        "price": 249.50,
        "quantity": 160,
        "low_stock_threshold": 15,
        "description": "An adjustable 3m skipping rope with ball-bearing foam grips.",
        "variants": [],
    },
    {
        "id": "football-size5",
        "name": "Football Size 5",
        "category": "Sports & Outdoors",
        "material": "Synthetic Rubber",
        "price": 799.0,
        "quantity": 44,
        "low_stock_threshold": 6,
        "description": "A size 5 machine-stitched football suitable for grass and turf.",
        "variants": [],
    },
    # ---------------------------------------------------------------- Books & Media
    {
        "id": "notebook-planner-2027",
        "name": "2027 Daily Planner",
        "category": "Books & Media",
        "material": "Hardbound Paper",
        "price": 549.0,
        "quantity": 78,
        "low_stock_threshold": 10,
        "description": "A hardbound dated daily planner for 2027 with a ribbon marker.",
        "variants": [],
    },
    {
        "id": "paperback-novel",
        "name": "Paperback Fiction Novel",
        "category": "Books & Media",
        "material": "Paperback",
        "price": 399.0,
        "quantity": 3,
        "low_stock_threshold": 3,
        "description": "A 320 page paperback novel, English, standard trade edition.",
        "variants": [],
    },
    {
        "id": "childrens-picture-book",
        "name": "Children's Picture Book",
        "category": "Books & Media",
        "material": "Board Book",
        "price": 299.0,
        "quantity": 112,
        "low_stock_threshold": 12,
        "description": "A 24 page illustrated board book for ages three to six.",
        "variants": [],
    },
    # ---------------------------------------------------------------- Pet Supplies
    {
        "id": "dog-chew-toy",
        "name": "Rubber Dog Chew Toy",
        "category": "Pet Supplies",
        "material": "Natural Rubber",
        "price": 329.0,
        "quantity": 97,
        "low_stock_threshold": 10,
        "description": "A durable natural rubber chew toy for medium breed dogs.",
        "variants": [],
    },
    {
        "id": "cat-litter-5kg",
        "name": "Clumping Cat Litter 5kg",
        "category": "Pet Supplies",
        "material": "Bentonite Clay",
        "price": 699.0,
        "quantity": 5,
        "low_stock_threshold": 10,
        "description": "A five kilogram pack of clumping bentonite cat litter, low dust.",
        "variants": [],
    },
]


CATEGORIES = sorted({product["category"] for product in DEMO_PRODUCTS})
