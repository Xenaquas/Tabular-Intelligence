"""Allowlist analytical syntax in DuckDB's own serialized parse tree."""

import json

MAX_SQL_BYTES = 32_768
MAX_AST_NODES = 4096

FUNCTIONS = frozenset("""
    abs avg ceil ceiling coalesce concat corr count count_star date_diff date_part
    date_trunc day floor greatest least length lower ltrim max mean median min
    month nullif pow power quantile_cont replace round rtrim sqrt stddev stddev_pop
    stddev_samp strftime substr substring sum trim upper var_pop var_samp variance
    year + - * / // % ~~ !~~ ~~* !~~*
""".split())
WINDOW_FUNCTIONS = frozenset("avg count count_star dense_rank lag lead max min rank row_number sum".split())
TYPES = frozenset("""
    SQLNULL BOOLEAN TINYINT SMALLINT INTEGER BIGINT HUGEINT UTINYINT USMALLINT
    UINTEGER UBIGINT UHUGEINT FLOAT DOUBLE DECIMAL VARCHAR DATE TIME TIMESTAMP
    TIMESTAMP_S TIMESTAMP_MS TIMESTAMP_NS TIMESTAMP_TZ INTERVAL
""".split())
QUERY_NODES = {"SELECT_NODE", "SET_OPERATION_NODE"}
TABLE_NODES = {"BASE_TABLE", "JOIN", "SUBQUERY", "EMPTY", "EMPTY_FROM"}
TYPE_DETAILS = {"DECIMAL_TYPE_INFO"}
MODIFIERS = {"ORDER_MODIFIER", "LIMIT_MODIFIER", "DISTINCT_MODIFIER", "ORDER_DEFAULT",
             "ASCENDING", "DESCENDING"}
EXPRESSIONS = {
    "BETWEEN": {"COMPARE_BETWEEN", "COMPARE_NOT_BETWEEN"},
    "CASE": {"CASE_EXPR"},
    "CAST": {"OPERATOR_CAST"},
    "COLUMN_REF": {"COLUMN_REF"},
    "COMPARISON": {"COMPARE_EQUAL", "COMPARE_NOTEQUAL", "COMPARE_LESSTHAN",
                   "COMPARE_GREATERTHAN", "COMPARE_LESSTHANOREQUALTO",
                   "COMPARE_GREATERTHANOREQUALTO", "COMPARE_DISTINCT_FROM",
                   "COMPARE_NOT_DISTINCT_FROM"},
    "CONJUNCTION": {"CONJUNCTION_AND", "CONJUNCTION_OR"},
    "CONSTANT": {"VALUE_CONSTANT"},
    "FUNCTION": {"FUNCTION"},
    "OPERATOR": {"OPERATOR_IS_NULL", "OPERATOR_IS_NOT_NULL", "OPERATOR_NOT",
                 "OPERATOR_COALESCE", "OPERATOR_NULLIF", "COMPARE_IN", "COMPARE_NOT_IN"},
    "PARAMETER": {"VALUE_PARAMETER"},
    "STAR": {"STAR"},
    "SUBQUERY": {"SUBQUERY"},
    "WINDOW": {"WINDOW_AGGREGATE", "WINDOW_RANK", "WINDOW_RANK_DENSE",
               "WINDOW_ROW_NUMBER", "WINDOW_LEAD", "WINDOW_LAG"},
}


class SQLPolicyError(ValueError):
    """The request falls outside the supported analytical SQL grammar."""


def identifier(value: str) -> str:
    if not isinstance(value, str) or not value or "\0" in value:
        raise SQLPolicyError("Invalid SQL identifier.")
    return '"' + value.replace('"', '""') + '"'


def validate_sql(connection, query, approved_tables):
    """Accept one query and validate nested nodes using lexical CTE scopes."""
    if not isinstance(query, str) or not query or len(query.encode("utf-8")) > MAX_SQL_BYTES:
        raise SQLPolicyError("SQL exceeds the supported input size.")
    document = json.loads(connection.execute("SELECT json_serialize_sql(?)", [query]).fetchone()[0])
    statements = document.get("statements", [])
    if document.get("error") or len(statements) != 1:
        raise SQLPolicyError("Only one analytical SELECT statement is allowed.")
    root = statements[0]["node"]
    if root.get("type") not in QUERY_NODES:
        raise SQLPolicyError("Only analytical SELECT queries are allowed.")
    remaining = MAX_AST_NODES

    def visit(node, visible, depth=0):
        nonlocal remaining
        remaining -= 1
        if remaining < 0 or depth > 96:
            raise SQLPolicyError("SQL exceeds the supported complexity.")
        if isinstance(node, list):
            for child in node:
                visit(child, visible, depth + 1)
            return
        if not isinstance(node, dict):
            return

        kind = node.get("type")
        cls = node.get("class")
        if cls is not None:
            if kind not in EXPRESSIONS.get(cls, ()):
                raise SQLPolicyError("Unsupported SQL expression.")
        elif isinstance(kind, str) and kind not in QUERY_NODES | TABLE_NODES | MODIFIERS | TYPE_DETAILS:
            raise SQLPolicyError("Unsupported SQL node.")

        if any(node.get(field) for field in ("schema", "catalog", "schema_name", "catalog_name",
                                             "sample", "at_clause", "export_state", "extension_info")):
            raise SQLPolicyError("Qualified or external SQL objects are prohibited.")
        if "id" in node and node["id"] not in TYPES:
            raise SQLPolicyError("Unsupported SQL type.")
        if cls in {"FUNCTION", "WINDOW"}:
            allowed = FUNCTIONS if cls == "FUNCTION" else WINDOW_FUNCTIONS
            if node.get("function_name", "").lower() not in allowed:
                raise SQLPolicyError("Unsupported SQL function.")
        if kind == "BASE_TABLE" and node["table_name"].casefold() not in visible:
            raise SQLPolicyError("SQL relation is outside the approved dataset scope.")
        if kind == "JOIN" and (node.get("ref_type") != "REGULAR" or
                               node.get("join_type") not in {"INNER", "LEFT", "RIGHT", "OUTER", "FULL"}):
            raise SQLPolicyError("Unsupported SQL join.")
        if cls == "STAR" and (node.get("columns") or node.get("expr")):
            raise SQLPolicyError("Dynamic column expansion is prohibited.")

        if isinstance(kind, str) and kind in QUERY_NODES:
            for entry in node.get("cte_map", {}).get("map", []):
                definition = entry["value"]
                visit(definition["query"], visible, depth + 1)
                visible = visible | {entry["key"].casefold()}

        for field, child in node.items():
            if field != "cte_map":
                visit(child, visible, depth + 1)

    visit(root, frozenset(t.casefold() for t in approved_tables))
