from __future__ import annotations

from typing import Any


def openapi_document() -> dict[str, Any]:
    """Return the OpenAPI contract for the local read-only JSON API."""

    json_response: dict[str, Any] = {"200": {"description": "JSON payload"}}
    security: list[dict[str, Any]] = [{"bearerAuth": []}]
    paths: dict[str, Any] = {
        "/metrics": {
            "get": {
                "summary": (
                    "Request counters (requests, errors, per-path counts), uptime, and "
                    "optional latency percentile (percentile: 0<q<1) and SLO hit "
                    "fields (slo_target: 0<t<=1)"
                ),
                "security": [],
                "parameters": [
                    {
                        "name": "percentile",
                        "in": "query",
                        "required": False,
                        "schema": {
                            "type": "number",
                            "exclusiveMinimum": 0,
                            "exclusiveMaximum": 1,
                        },
                    },
                    {
                        "name": "slo_target",
                        "in": "query",
                        "required": False,
                        "schema": {
                            "type": "number",
                            "exclusiveMinimum": 0,
                            "maximum": 1,
                        },
                    },
                ],
                "responses": {
                    "200": {"description": "JSON metrics payload"},
                    "400": {
                        "description": (
                            "invalid_query: percentile or slo_target is non-numeric, "
                            "empty, non-finite, or out of range"
                        )
                    },
                },
            }
        },
        "/health": {
            "get": {
                "summary": "Readiness and version",
                "responses": json_response,
            }
        },
        "/api/diagnosis": {
            "get": {
                "summary": "Store counts, latest visible row and panel provenance at a cut",
                "security": security,
                "parameters": [
                    {"name": "as_of", "in": "query", "schema": {"type": "string", "format": "date-time"}},
                ],
                "responses": json_response,
            }
        },
        "/api/entities": {
            "get": {
                "summary": (
                    "Entity coverage index: union of entities with observations and "
                    "entities with visible theses, cut at as_of"
                ),
                "security": security,
                "parameters": [
                    {"name": "as_of", "in": "query", "schema": {"type": "string", "format": "date-time"}},
                ],
                "responses": json_response,
            }
        },
        "/api/as_of": {
            "get": {
                "summary": "Observations published at or before an as-of time (observed mode reads the ingest clock)",
                "security": security,
                "parameters": [
                    {"name": "entity_id", "in": "query", "required": True, "schema": {"type": "string"}},
                    {"name": "as_of", "in": "query", "schema": {"type": "string", "format": "date-time"}},
                    {"name": "mode", "in": "query", "schema": {"enum": ["published", "observed"]}},
                    {"name": "kind", "in": "query", "schema": {"type": "string"}},
                    {"name": "limit", "in": "query", "schema": {"type": "integer"}},
                    {"name": "newest_first", "in": "query", "schema": {"type": "boolean", "default": False}},
                    {"name": "offset", "in": "query", "schema": {"type": "integer"}},
                ],
                "responses": json_response,
            }
        },
        "/api/theses": {
            "get": {
                "summary": "Theses",
                "security": security,
                "parameters": [
                    {"name": "as_of", "in": "query", "schema": {"type": "string", "format": "date-time"}},
                ],
                "responses": json_response,
            }
        },
        "/api/thesis-status": {
            "get": {
                "summary": "Lifecycle status and cited transitions for one belief",
                "security": security,
                "parameters": [
                    {"name": "thesis_id", "in": "query", "required": True, "schema": {"type": "string"}},
                    {"name": "as_of", "in": "query", "schema": {"type": "string", "format": "date-time"}},
                ],
                "responses": json_response,
            }
        },
        "/api/forecasts": {
            "get": {
                "summary": "Forecast ledger",
                "security": security,
                "parameters": [
                    {"name": "as_of", "in": "query", "schema": {"type": "string", "format": "date-time"}},
                ],
                "responses": json_response,
            }
        },
        "/api/calibrate": {
            "get": {
                "summary": "Calibration report",
                "security": security,
                "parameters": [
                    {"name": "as_of", "in": "query", "schema": {"type": "string", "format": "date-time"}},
                ],
                "responses": json_response,
            }
        },
        "/api/brief": {
            "get": {
                "summary": "Brief for one entity",
                "security": security,
                "parameters": [
                    {"name": "entity_id", "in": "query", "schema": {"type": "string"}},
                    {"name": "as_of", "in": "query", "schema": {"type": "string", "format": "date-time"}},
                ],
                "responses": json_response,
            }
        },
        "/api/narrate": {
            "get": {
                "summary": "Offline template narration of a cited entity brief",
                "security": security,
                "parameters": [
                    {"name": "entity_id", "in": "query", "required": True, "schema": {"type": "string"}},
                    {"name": "benchmark", "in": "query", "schema": {"type": "string"}},
                    {"name": "as_of", "in": "query", "schema": {"type": "string", "format": "date-time"}},
                ],
                "responses": json_response,
            }
        },
        "/api/snapshot": {
            "get": {
                "summary": "Hash-addressed as-of observation snapshot",
                "security": security,
                "parameters": [
                    {"name": "entity_id", "in": "query", "required": True, "schema": {"type": "string"}},
                    {"name": "as_of", "in": "query", "schema": {"type": "string", "format": "date-time"}},
                ],
                "responses": json_response,
            }
        },
        "/api/panels": {
            "get": {"summary": "Available panels", "security": security, "responses": json_response}
        },
    }
    for panel in ("market", "sector", "stock"):
        parameters: list[dict[str, Any]] = [
            {"name": "fixture", "in": "query", "schema": {"type": "string"}},
            {"name": "as_of", "in": "query", "schema": {"type": "string", "format": "date-time"}},
        ]
        if panel == "stock":
            parameters.extend(
                [
                    {"name": "entity_id", "in": "query", "required": True, "schema": {"type": "string"}},
                ]
            )
        paths[f"/api/panels/{panel}"] = {
            "get": {
                "summary": f"{panel.title()} panel",
                "security": security,
                "parameters": parameters,
                "responses": json_response,
            }
        }
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "Janus local JSON API",
            "version": "0.1.0",
            "description": "Read-only local API for the DSH plugin; research tooling, not advice.",
        },
        "components": {
            "securitySchemes": {
                "bearerAuth": {"type": "http", "scheme": "bearer"}
            }
        },
        "paths": paths,
    }
