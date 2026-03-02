"""
Automated Product Placement Engine
====================================
Finds the optimal shelf for a product using a 5-step priority:
  Step 1 – Zone/Shelf category must match the product category.
  Step 2 – Shelf must have enough available_volume; prefer smallest waste (Best-Fit).
  Step 3 – Turnover rate → aisle priority (high=low aisle, low=high aisle).
  Step 4 – Handling type → level priority.
  Step 5 – Bay priority: prefer smallest available bay number (B1 < B2 < B3 …).
"""

from typing import Optional


# --- Turnover aisle rank helper ------------------------------------------
# We resolve "medium" turnover at query time: we get the full sorted aisle
# list for each zone and pick the shelf whose aisle_num is nearest to the
# middle. A CASE in ORDER BY handles high/low; medium is a post-SQL pick.

HANDLING_LEVEL_PRIORITY = {
    # handling_type_lower -> list of preferred level_nums in priority order
    "fragile": [3, 4, 2, 5, 1, 6],
    "standard_heavy": [1, 2, 3, 4, 5, 6],
    "standard_light": [5, 6, 4, 3, 2, 1],
    "standard": [1, 2, 3, 4, 5, 6],   # fallback
}


def _handling_key(handling_type: Optional[str], weight: Optional[float]) -> str:
    """Resolve the handling key used for level priority lookup."""
    ht = (handling_type or "standard").lower()
    if ht == "fragile":
        return "fragile"
    if ht.startswith("standard"):
        # Heavy = weight > 20 kg (configurable threshold)
        if weight and weight > 20:
            return "standard_heavy"
        return "standard_light"
    return "standard"


def _build_level_case(handling_key: str) -> str:
    """
    Returns a SQL CASE expression that assigns a priority rank to level_num.
    Rank 1 = most preferred, higher = less preferred.
    """
    levels = HANDLING_LEVEL_PRIORITY.get(handling_key, HANDLING_LEVEL_PRIORITY["standard"])
    # Build: CASE WHEN level_num = X THEN 1 WHEN level_num = Y THEN 2 … ELSE 99 END
    whens = " ".join(
        f"WHEN s.level_num = {lvl} THEN {rank + 1}"
        for rank, lvl in enumerate(levels)
    )
    return f"CASE {whens} ELSE 99 END"


def match_shelf_in_memory(
    shelves: list[dict],
    product: dict,
    quantity: int,
    measured_width: float = 0,
    measured_depth: float = 0,
    measured_height: float = 0,
    measured_weight: float = 0
) -> tuple[Optional[dict], dict]:
    """
    Core matching logic that operates on a list of shelf dictionaries in memory.
    Returns (chosen_shelf, failure_reasons).
    """
    category = product.get("category")
    handling_type = product.get("handling_type")
    turnover_rate = (product.get("turnover_rate") or "medium").lower()

    # Measurements represent the TOTAL box/batch dimensions
    needed_volume = float(measured_width) * float(measured_depth) * float(measured_height)
    needed_weight = float(measured_weight)

    reasons = {"category_mismatch": 0, "insufficient_volume": 0, "weight_limit_exceeded": 0, "total_shelves_checked": len(shelves)}

    # 1. Filter candidates
    candidates = []
    for s in shelves:
        # Category check
        cat_match = False
        if not s.get("product_category") or s["product_category"].strip() == "" or not category:
            cat_match = True
        elif s["product_category"].lower() == category.lower():
            cat_match = True
        
        if not cat_match:
            reasons["category_mismatch"] += 1
            continue

        # Volume / Weight check
        avail_vol = float(s.get("available_volume") or 0)
        max_w = float(s.get("max_weight") or 0)
        curr_w = float(s.get("current_weight") or 0)

        if needed_volume > 0 and avail_vol < needed_volume:
            reasons["insufficient_volume"] += 1
            continue
        if (max_w - curr_w) < needed_weight:
            reasons["weight_limit_exceeded"] += 1
            continue
        
        candidates.append(s)

    if not candidates:
        return None, reasons

    # 2. Add sorting priority to shelf dicts and sort
    handling_key = _handling_key(handling_type, needed_weight)
    level_prio = HANDLING_LEVEL_PRIORITY.get(handling_key, HANDLING_LEVEL_PRIORITY["standard"])
    level_rank_map = {lvl: rank for rank, lvl in enumerate(level_prio)}

    for s in candidates:
        s["_cat_prio"] = 0 if s.get("product_category") and s["product_category"].lower() == (category or "").lower() else 1
        s["_vol"] = float(s.get("available_volume") or 0)
        s["_lvl_rank"] = level_rank_map.get(s.get("level_num"), 99)
        s["_aisle"] = s.get("aisle_num") or 0
        s["_bay"] = s.get("bay_num") or 0

    def sort_key(s):
        aisle_val = -s["_aisle"] if turnover_rate == "low" else s["_aisle"]
        return (s["_cat_prio"], s["_vol"], s["_lvl_rank"], aisle_val, s["_bay"])

    candidates.sort(key=sort_key)

    # 3. Handle medium turnover median picks (Ensuring we ONLY pick between top category matches)
    chosen = candidates[0]
    if turnover_rate == "medium":
        # Narrow down to BEST category priority candidates first (e.g. perfect matches vs fallback nulls)
        best_cat_prio = candidates[0]["_cat_prio"]
        best_priority_candidates = [c for c in candidates if c["_cat_prio"] == best_cat_prio]
        
        aisles = sorted(list(set(c["_aisle"] for c in best_priority_candidates)))
        if len(aisles) >= 3:
            mid_aisle = aisles[len(aisles) // 2]
        elif len(aisles) == 2:
            mid_aisle = aisles[1]
        else:
            mid_aisle = aisles[0]
        
        # Pick best shelf within chosen median aisle (from the best priority list)
        mid_candidates = [c for c in best_priority_candidates if c["_aisle"] == mid_aisle]
        chosen = mid_candidates[0] if mid_candidates else candidates[0]

    return chosen, reasons


def find_optimal_shelf(
    conn,
    product_id: int,
    quantity: int,
    warehouse_id: int,
    measured_width: float = 0,
    measured_depth: float = 0,
    measured_height: float = 0,
    measured_weight: float = 0
) -> Optional[dict]:
    """
    Backward compatible wrapper that fetches data from DB and uses in-memory matcher.
    """
    cur = conn.cursor()
    try:
        cur.execute("SELECT category, handling_type, turnover_rate FROM products WHERE id = %s", (product_id,))
        product = cur.fetchone()
        if not product:
            return None

        cur.execute(
            """
            SELECT s.id AS shelf_id, s.shelf_code, s.aisle_num, s.bay_num, s.level_num, 
                   s.bin_num, s.max_weight, s.current_weight, 
                   CAST(s.available_volume AS FLOAT) AS available_volume,
                   z.zone_name, z.product_category
            FROM shelves s
            JOIN zones z ON s.zone_id = z.id
            JOIN floors f ON z.floor_id = f.id
            WHERE f.warehouse_id = %s AND s.status = 'active'
            """,
            (warehouse_id,)
        )
        shelves = cur.fetchall()
        
        shelf, _reasons = match_shelf_in_memory(
            shelves, product, quantity, 
            measured_width, measured_depth, measured_height, measured_weight
        )
        return shelf
    finally:
        cur.close()
