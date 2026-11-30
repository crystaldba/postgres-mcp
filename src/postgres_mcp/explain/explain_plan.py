# ruff: noqa: E501

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING
from typing import Any

from pglast.ast import Node
from pglast.ast import SelectStmt

from ..artifacts import ErrorResult
from ..artifacts import ExplainPlanArtifact
from ..sql import IndexDefinition
from ..sql import SafeSqlDriver
from ..sql import SqlBindParams
from ..sql import check_postgres_version_requirement
from ..sql.statement_check import EXPLAINABLE_STATEMENT_TYPES
from ..sql.statement_check import SqlInputError
from ..sql.statement_check import check_explain_batch
from ..sql.statement_check import check_single_statement

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from ..sql.sql_driver import SqlDriver


class ExplainPlanTool:
    """Tool for generating and analyzing PostgreSQL explain plans."""

    def __init__(self, sql_driver: SqlDriver):
        self.sql_driver = sql_driver

    async def replace_query_parameters_if_needed(self, sql_query: str) -> tuple[str, bool]:
        """Replace bind variables with sample values in a query."""
        use_generic_plan = False
        has_bind_variables = self._has_bind_variables(sql_query)

        # If query has bind variables, check PostgreSQL version for generic plan support
        if has_bind_variables:
            has_like = self._has_like_expressions(sql_query)

            meets_pg_version_requirement, _message = await check_postgres_version_requirement(
                self.sql_driver, min_version=16, feature_name="Generic plan with bind variables ($1, $2, etc.)"
            )

            # If PostgreSQL < 16 or the query has LIKE expressions (which don't work with GENERIC_PLAN)
            if not meets_pg_version_requirement or has_like:
                # Replace bind variables with sample values
                logger.debug("Replacing bind variables with sample values in query")
                if meets_pg_version_requirement and has_like:
                    logger.debug("LIKE expressions detected, using parameter replacement instead of GENERIC_PLAN")
                bind_params = SqlBindParams(self.sql_driver)
                modified_query = await bind_params.replace_parameters(sql_query)
                logger.debug(f"Original query: {sql_query}")
                logger.debug(f"Modified query: {modified_query}")
                sql_query = modified_query
            else:
                use_generic_plan = True

        return sql_query, use_generic_plan

    async def explain(self, sql_query: str, do_analyze: bool = False) -> ExplainPlanArtifact | ErrorResult:
        """
        Generate an EXPLAIN plan for a SQL query.

        Args:
            sql_query: The SQL query to explain

        Returns:
            ExplainPlanArtifact or ErrorResult
        """
        try:
            modified_sql_query, use_generic_plan = await self.prepare_statement(sql_query)
        except SqlInputError as e:
            return ErrorResult(str(e))
        return await self._run_explain_query(modified_sql_query, analyze=do_analyze, generic_plan=use_generic_plan)

    async def prepare_statement(
        self,
        sql_query: str,
        allowed: tuple[type[Node], ...] = EXPLAINABLE_STATEMENT_TYPES,
        what: str = "The query to explain",
    ) -> tuple[str, bool]:
        """Check that ``sql_query`` is exactly one statement of an allowed kind and prepare it for EXPLAIN.

        Returns the statement's own text (with bind parameters replaced by sample values when
        needed) and whether GENERIC_PLAN should be used.

        Raises:
            SqlInputError: if the text is not exactly one allowed statement.
        """
        checked = check_single_statement(sql_query, allowed, what)
        modified_sql_query, use_generic_plan = await self.replace_query_parameters_if_needed(checked.text)
        if modified_sql_query != checked.text:
            # Parameter replacement edits the text, so check the result again.
            modified_sql_query = check_single_statement(
                modified_sql_query, allowed, f"{what} (after bind parameters were replaced with sample values)"
            ).text
        return modified_sql_query, use_generic_plan

    async def explain_analyze(self, sql_query: str) -> ExplainPlanArtifact | ErrorResult:
        """
        Generate an EXPLAIN ANALYZE plan for a SQL query.

        Args:
            sql_query: The SQL query to explain and analyze

        Returns:
            ExplainPlanArtifact or ErrorResult
        """
        return await self.explain(sql_query, do_analyze=True)

    async def explain_with_hypothetical_indexes(
        self, sql_query: str, hypothetical_indexes: list[dict[str, Any]]
    ) -> ExplainPlanArtifact | ErrorResult:
        """
        Generate an explain plan for a query as if certain indexes existed.

        Args:
            sql_query: The SQL query to explain
            hypothetical_indexes: List of index definitions as dictionaries

        Returns:
            ExplainPlanArtifact or ErrorResult
        """
        try:
            # Validate index definitions format
            if not isinstance(hypothetical_indexes, list):
                return ErrorResult(f"Expected list of index definitions, got {type(hypothetical_indexes)}")

            index_definitions = []
            for position, idx in enumerate(hypothetical_indexes, start=1):
                if not isinstance(idx, dict):
                    return ErrorResult(f"Expected dictionary for index definition, got {type(idx)}")
                if "table" not in idx:
                    return ErrorResult("Missing 'table' in index definition")
                if "columns" not in idx:
                    return ErrorResult("Missing 'columns' in index definition")
                unknown_keys = set(idx) - {"table", "columns", "using", "schema"}
                if unknown_keys:
                    return ErrorResult(f"Hypothetical index #{position} has unknown keys: {', '.join(sorted(map(str, unknown_keys)))}")
                try:
                    index_definitions.append(
                        IndexDefinition.from_spec(
                            table=idx["table"],
                            columns=idx["columns"],
                            using=idx.get("using") or "btree",
                            schema=idx.get("schema"),
                        )
                    )
                except ValueError as e:
                    return ErrorResult(f"Invalid hypothetical index #{position}: {e}")
            indexes = frozenset(index_definitions)

            # Check the statement and replace bind variables if needed
            try:
                modified_sql_query, use_generic_plan = await self.prepare_statement(sql_query)
            except SqlInputError as e:
                return ErrorResult(str(e))

            # Generate the explain plan using the static method
            plan_data = await self.generate_explain_plan_with_hypothetical_indexes(modified_sql_query, indexes, use_generic_plan)

            # Check if we got a valid plan
            if not plan_data or not isinstance(plan_data, dict) or "Plan" not in plan_data:
                return ErrorResult("Failed to generate a valid explain plan with the hypothetical indexes")

            try:
                # Convert the plan data to an ExplainPlanArtifact
                return ExplainPlanArtifact.from_json_data(plan_data)
            except Exception as e:
                return ErrorResult(f"Error converting explain plan: {e}")

        except Exception as e:
            logger.error(f"Error in explain_with_hypothetical_indexes: {e}", exc_info=True)
            return ErrorResult(f"Error generating explain plan with hypothetical indexes: {e}")

    def _has_bind_variables(self, query: str) -> bool:
        """Check if a query contains bind variables ($1, $2, etc)."""
        return bool(re.search(r"\$\d+", query))

    def _has_like_expressions(self, query: str) -> bool:
        """Check if a query contains LIKE expressions, which don't work with GENERIC_PLAN."""
        return bool(re.search(r"\bLIKE\b", query, re.IGNORECASE))

    async def _run_explain_query(
        self,
        query: str,
        analyze: bool = False,
        generic_plan: bool = False,
        allowed: tuple[type[Node], ...] = EXPLAINABLE_STATEMENT_TYPES,
    ) -> ExplainPlanArtifact | ErrorResult:
        try:
            explain_options = ["FORMAT JSON"]
            if analyze:
                explain_options.append("ANALYZE")
            if generic_plan:
                explain_options.append("GENERIC_PLAN")

            explain_q = f"EXPLAIN ({', '.join(explain_options)}) {query}"
            # Check the text that is sent, not only its parts.
            inner = check_explain_batch(explain_q, prefix_statements=0, allowed=allowed, analyze=analyze)
            logger.debug(f"RUNNING EXPLAIN QUERY: {explain_q}")
            if analyze:
                # EXPLAIN ANALYZE executes the statement. Run it in a transaction that is always
                # rolled back so that its changes are not kept; a SELECT also gets a READ ONLY
                # transaction, so a write it attempts (for example through a data-modifying WITH
                # or a function) fails. In restricted mode SafeSqlDriver refuses EXPLAIN ANALYZE.
                rows = await self.sql_driver.execute_query_and_roll_back(explain_q, read_only=isinstance(inner, SelectStmt))  # type: ignore
            else:
                # Plain EXPLAIN only plans the statement; it still runs in a read-only transaction
                # that is rolled back, so nothing evaluated during planning can write.
                rows = await self.sql_driver.execute_query(explain_q, force_readonly=True)  # type: ignore
            if rows is None:
                return ErrorResult("No results returned from EXPLAIN")

            query_plan_data = rows[0].cells["QUERY PLAN"]

            if not isinstance(query_plan_data, list):
                return ErrorResult(f"Expected list from EXPLAIN, got {type(query_plan_data)}")
            if len(query_plan_data) == 0:
                return ErrorResult("No results returned from EXPLAIN")

            plan_dict = query_plan_data[0]
            if not isinstance(plan_dict, dict):
                return ErrorResult(f"Expected dict in EXPLAIN result list, got {type(plan_dict)} with value {plan_dict}")

            try:
                return ExplainPlanArtifact.from_json_data(plan_dict)
            except Exception as e:
                return ErrorResult(f"Internal error converting explain plan - do not retry: {e}")
        except SqlInputError as e:
            return ErrorResult(str(e))
        except Exception as e:
            return ErrorResult(f"Error executing explain plan: {e}")

    async def generate_explain_plan_with_hypothetical_indexes(
        self,
        query_text: str,
        indexes: frozenset[IndexDefinition],
        use_generic_plan: bool = False,
        dta=None,
        allowed: tuple[type[Node], ...] = EXPLAINABLE_STATEMENT_TYPES,
    ) -> dict[str, Any]:
        """
        Generate an explain plan for a query with specified indexes.

        Args:
            sql_driver: SQL driver to execute the query
            query_text: The SQL query to explain
            indexes: A frozenset of IndexConfig objects representing the indexes to enable

        Returns:
            The explain plan as a dictionary
        """
        try:
            # Create the indexes query
            create_indexes_query = "SELECT hypopg_reset();"
            if len(indexes) > 0:
                create_indexes_query += SafeSqlDriver.param_sql_to_query(
                    "SELECT hypopg_create_index({});" * len(indexes),
                    [idx.definition for idx in indexes],
                )

            # Execute explain with the indexes
            explain_options = ["FORMAT JSON"]
            if use_generic_plan:
                explain_options.append("GENERIC_PLAN")
            if indexes:
                explain_options.append("COSTS TRUE")

            explain_plan_query = f"{create_indexes_query}EXPLAIN ({', '.join(explain_options)}) {query_text}"
            # The server composes the HypoPG calls and the EXPLAIN; check that the result is exactly
            # those statements, ending with one EXPLAIN of an allowed statement.
            check_explain_batch(explain_plan_query, prefix_statements=1 + len(indexes), allowed=allowed, analyze=False)
            # Planning only: run read-only and roll back. HypoPG keeps hypothetical indexes in
            # backend memory, so creating them needs no write access.
            plan_result = await self.sql_driver.execute_query(explain_plan_query, force_readonly=True)  # type: ignore

            # Extract the plan
            if plan_result and plan_result[0].cells.get("QUERY PLAN"):
                plan_data = plan_result[0].cells.get("QUERY PLAN")
                if isinstance(plan_data, list) and len(plan_data) > 0:
                    return plan_data[0]
                elif dta is not None:
                    dta.dta_trace(f"      - plan_data is an empty list with plan_data type: {type(plan_data)}")

            if dta is not None:
                dta.dta_trace("      - returning empty plan")
            # Return empty plan if no result
            return {"Plan": {"Total Cost": float("inf")}}

        except Exception as e:
            logger.error(
                f"Error getting explain plan for query: {query_text} with error: {e}",
                exc_info=True,
            )
            raise e
