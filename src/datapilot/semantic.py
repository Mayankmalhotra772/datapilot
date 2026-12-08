"""Semantic layer: what the warehouse means, not just what it contains.

A raw warehouse exposes `ss_net_paid` and `ss_ext_sales_price`. A business user
asks for "revenue". The semantic layer is where the company writes down which
one it means, which columns are personal data, and which words are ambiguous
enough that the agent must ask before answering.

This is configuration, deliberately kept apart from the agent's code: in a real
deployment it is owned by a data-governance team, not by whoever tunes prompts.
"""

from __future__ import annotations

TABLE_DOCS = {
    "store_sales": "One row per item sold in a physical store. Fact table.",
    "store_returns": "One row per item returned to a physical store.",
    "catalog_sales": "One row per item sold through the mail-order catalog.",
    "catalog_returns": "Returns of catalog sales.",
    "web_sales": "One row per item sold on the website.",
    "web_returns": "Returns of web sales.",
    "inventory": "Weekly on-hand quantity per item per warehouse.",
    "date_dim": "Calendar: d_date, d_year, d_moy (month 1-12), d_qoy (quarter 1-4), d_day_name.",
    "time_dim": "Time of day for sales.",
    "item": "Product catalog: i_category, i_class, i_brand, i_product_name, i_current_price.",
    "store": "Physical stores: s_store_name, s_city, s_state, s_market_desc.",
    "region_map": "Maps US state codes to sales regions (North, South, East, West, Central).",
    "customer": "Customers. Contains personal data.",
    "customer_address": "Customer postal addresses. Contains personal data.",
    "customer_demographics": "Customer gender, marital status, education, credit rating.",
    "household_demographics": "Household income band, dependents, vehicle count.",
    "income_band": "Income band ranges.",
    "promotion": "Marketing promotions and channels.",
    "warehouse": "Distribution warehouses.",
    "ship_mode": "Shipping methods.",
    "reason": "Return reasons.",
    "call_center": "Customer call centers.",
    "catalog_page": "Catalog pages.",
    "web_page": "Website pages.",
    "web_site": "Websites.",
}

# Direct identifiers: never exposed to non-admin roles, in any clause.
PII_COLUMNS = {
    "customer": {"c_first_name", "c_last_name", "c_email_address", "c_login", "c_salutation",
                 "c_birth_day", "c_birth_month", "c_birth_year", "c_customer_id"},
    "customer_address": {"ca_street_number", "ca_street_name", "ca_street_type",
                         "ca_suite_number", "ca_zip", "ca_address_id"},
}

# Sensitive attributes: allowed to marketing only in aggregate, never row-level.
SENSITIVE_COLUMNS = {
    "customer_demographics": {"cd_credit_rating", "cd_purchase_estimate"},
    "household_demographics": {"hd_buy_potential"},
}

METRICS = {
    "gross_revenue": {
        "definition": "Store sales before discounts and returns",
        "sql": "SUM(ss_ext_sales_price)", "table": "store_sales"},
    "net_revenue": {
        "definition": "Amount customers actually paid in store, after discounts, before tax",
        "sql": "SUM(ss_net_paid)", "table": "store_sales"},
    "net_profit": {
        "definition": "Store net profit after cost of goods",
        "sql": "SUM(ss_net_profit)", "table": "store_sales"},
    "units_sold": {"definition": "Items sold in store", "sql": "SUM(ss_quantity)", "table": "store_sales"},
    "return_amount": {"definition": "Value of store returns", "sql": "SUM(sr_return_amt)",
                      "table": "store_returns"},
    "orders": {"definition": "Distinct store tickets", "sql": "COUNT(DISTINCT ss_ticket_number)",
               "table": "store_sales"},
}

# Terms the business uses loosely. The agent must ask which is meant.
AMBIGUOUS_TERMS = {
    "revenue": ["gross_revenue", "net_revenue"],
    "sales": ["gross_revenue", "net_revenue", "units_sold"],
    "profit": ["net_profit"],
    "top customers": ["by net_revenue", "by orders"],
}

REGIONS = {
    "North": ["MN", "WI", "MI", "ND", "SD", "IA"],
    "South": ["TX", "OK", "AR", "LA", "MS", "AL", "GA", "FL", "TN", "KY", "SC", "NC", "VA"],
    "East": ["NY", "NJ", "PA", "MA", "CT", "RI", "VT", "NH", "ME", "MD", "DE", "WV", "OH"],
    "West": ["CA", "OR", "WA", "NV", "AZ", "UT", "ID", "MT", "WY", "CO", "NM", "AK", "HI"],
    "Central": ["IL", "IN", "MO", "KS", "NE"],
}
