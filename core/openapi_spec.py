#!/usr/bin/env python3
"""
XForwarder - OpenAPI 3.0.3 Specification Builder
Generates machine-readable REST API schema using strictly fictional RFC documentation IPs.
"""

from typing import Dict, Any


def build_openapi_spec(version: str = "1.9.0", server_url: str = "/") -> Dict[str, Any]:
    """Builds the complete OpenAPI 3.0.3 specification for XForwarder REST API."""
    clean_server = str(server_url or "/").rstrip("/") or "/"
    return {
        "openapi": "3.0.3",
        "info": {
            "title": "XForwarder REST API",
            "version": version,
            "description": (
                "Complete programmatic REST API for managing XForwarder multi-path relay rules, "
                "priorities, failover overrides, health probes, network quality telemetry, "
                "traffic accounting, relay services, API keys, and system updates. "
                "All endpoints are accessible under both `/api/...` and `/api/v1/...`."
            ),
            "license": {"name": "MIT"},
        },
        "servers": [
            {"url": clean_server, "description": "Active XForwarder Instance"},
            {"url": "https://203.0.113.10:8090", "description": "Fictional Direct Relay Example"},
            {"url": "https://203.0.113.10:8090/xfwd-admin", "description": "Fictional Secret Path Example"},
        ],
        "security": [
            {"bearerAuth": []},
            {"apiKeyAuth": []},
            {"sessionCookie": []},
            {"sessionHeader": []},
        ],
        "tags": [
            {"name": "Auth", "description": "Session authentication & identity inspection"},
            {"name": "API Keys", "description": "Scoped API key lifecycle management (admin scope)"},
            {"name": "Rules", "description": "Port forwarding rules CRUD, overrides & destination toggles"},
            {"name": "Settings", "description": "Global failover & probe engine configuration"},
            {"name": "Probing & Metrics", "description": "Live target probing, 50-probe packet loss & switch logs"},
            {"name": "Traffic", "description": "Kernel & proxy bandwidth accounting and resets"},
            {"name": "Import & Backup", "description": "Rule discovery, migration & backup import/export"},
            {"name": "Services & System", "description": "Relay service controls, network interfaces & OTA updates"},
            {"name": "Nodes", "description": "Primary and remote SSH server node orchestration & hardware profiling"},
            {"name": "Tunnels", "description": "Automated ESP-Direct, GRE-FOU, IPIP-FOU, TCP-TUN, UDP-ROTATE, BPF-TUN, Backhaul & XHTTP-Split orchestration, discovery & testing"},
            {"name": "DSR Routing", "description": "Manage RAM-only proto 53 DSR return-path detour routes, zero-loop preflight, IP/CIDR hop testing, broken prefix scanning & snapshots"},
        ],
        "components": {
            "securitySchemes": {
                "bearerAuth": {
                    "type": "http",
                    "scheme": "bearer",
                    "bearerFormat": "xfwd_key_...",
                    "description": "API Key passed via `Authorization: Bearer xfwd_...` header.",
                },
                "apiKeyAuth": {
                    "type": "apiKey",
                    "in": "header",
                    "name": "X-API-Key",
                    "description": "API Key passed via `X-API-Key: xfwd_...` header.",
                },
                "sessionCookie": {
                    "type": "apiKey",
                    "in": "cookie",
                    "name": "xfwd_session",
                    "description": "HttpOnly session cookie obtained from `POST /api/login`.",
                },
                "sessionHeader": {
                    "type": "apiKey",
                    "in": "header",
                    "name": "X-Session-Token",
                    "description": "Session token header obtained from `POST /api/login`.",
                },
            },
            "schemas": {
                "ErrorResponse": {
                    "type": "object",
                    "properties": {
                        "ok": {"type": "boolean", "example": False},
                        "error": {"type": "string", "example": "Unauthorized"},
                    },
                },
                "LoadBalanceTarget": {
                    "type": "object",
                    "required": ["target"],
                    "properties": {
                        "target": {"type": "string", "example": "10.200.1.2"},
                        "port": {"type": "integer", "minimum": 1, "maximum": 65535, "example": 443},
                        "port_range": {"type": "string", "example": "10000-10100"},
                        "weight": {"type": "integer", "minimum": 1, "maximum": 100, "default": 1},
                        "tunnel_iface": {"type": "string", "example": "gre1"},
                        "enabled": {"type": "boolean", "default": True},
                        "comment": {"type": "string", "example": "Exit Node A"},
                    },
                },
                "Destination": {
                    "type": "object",
                    "required": ["target"],
                    "properties": {
                        "priority": {"type": "integer", "minimum": 1, "example": 1},
                        "type": {
                            "type": "string",
                            "enum": [
                                "haproxy",
                                "nginx",
                                "nftables",
                                "nftables_dsr",
                                "nftables_dsr_relay",
                                "nftables_dsr_synack",
                                "nftables_dsr_direct",
                            ],
                            "example": "haproxy",
                        },
                        "target": {"type": "string", "example": "2001:db8:1::10"},
                        "port": {"type": "integer", "minimum": 1, "maximum": 65535, "example": 443},
                        "port_range": {"type": "string", "example": "10000-10100"},
                        "tunnel_iface": {"type": "string", "example": "gre1"},
                        "ingress_iface": {"type": "string", "example": "ipip1"},
                        "spoof_ip": {"type": "string", "example": "203.0.113.10"},
                        "snat_ip": {"type": "string", "example": "198.51.100.20"},
                        "exit_target": {"type": "string", "example": "198.51.100.50"},
                        "exit_port": {"type": "integer", "minimum": 1, "maximum": 65535, "example": 1036},
                        "dsr_exit_engine": {
                            "type": "string",
                            "enum": ["inherit", "haproxy", "kernel_tc"],
                            "default": "inherit",
                            "description": "3rd-hop forwarding engine on nftables_dsr_direct Exit nodes (auto-falls back to haproxy when proxy_protocol=true or exit_target is IPv6).",
                        },
                        "proxy_protocol": {"type": "boolean", "default": False},
                        "is_relay": {"type": "boolean", "default": False},
                        "enabled": {"type": "boolean", "default": True},
                        "comment": {"type": "string", "example": "Primary IPv6 Exit"},
                        "lb_enabled": {"type": "boolean", "default": False},
                        "lb_mode": {
                            "type": "string",
                            "enum": ["ip_hash", "round_robin", "random", "least_conn"],
                            "example": "ip_hash",
                        },
                        "lb_targets": {
                            "type": "array",
                            "items": {"$ref": "#/components/schemas/LoadBalanceTarget"},
                        },
                    },
                },
                "Rule": {
                    "type": "object",
                    "required": ["port", "destinations"],
                    "properties": {
                        "id": {"type": "string", "example": "rule-443"},
                        "port": {"type": "integer", "minimum": 1, "maximum": 65535, "example": 443},
                        "port_range": {"type": "string", "example": "10000-20000"},
                        "excluded_ports": {
                            "type": "array",
                            "items": {"type": "integer", "minimum": 1, "maximum": 65535},
                            "example": [22, 8090],
                        },
                        "protocol": {"type": "string", "enum": ["tcp", "udp", "both"], "default": "both"},
                        "category": {"type": "string", "maxLength": 48, "example": "Primary Relays"},
                        "active_priority": {"type": "integer", "minimum": 1, "default": 1},
                        "force_override": {"type": "integer", "minimum": 0, "default": 0},
                        "max_primary_latency_ms": {"type": "integer", "minimum": 50, "maximum": 1000, "example": 150},
                        "failover_policy": {
                            "type": "string",
                            "enum": ["inherit", "balanced", "outage_only", "threshold", "sticky_primary", "best_quality", "zero_loss"],
                            "default": "inherit",
                        },
                        "failover_params": {"$ref": "#/components/schemas/FailoverPolicyParams"},
                        "created_at": {"type": "number", "example": 1760000000.0},
                        "destinations": {
                            "type": "array",
                            "minItems": 1,
                            "items": {"$ref": "#/components/schemas/Destination"},
                        },
                    },
                },
                "ApiKeyCreate": {
                    "type": "object",
                    "required": ["name"],
                    "properties": {
                        "name": {"type": "string", "maxLength": 64, "example": "Automation Bot"},
                        "scope": {"type": "string", "enum": ["read", "write", "admin"], "default": "admin"},
                        "expires_in_days": {"type": "integer", "minimum": 0, "example": 90},
                    },
                },
                "ApiKeyMetadata": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "example": "key_a1b2c3d4"},
                        "name": {"type": "string", "example": "Automation Bot"},
                        "prefix": {"type": "string", "example": "xfwd_key_a1b2c3d4_9f8e..."},
                        "scope": {"type": "string", "enum": ["read", "write", "admin"]},
                        "enabled": {"type": "boolean"},
                        "expired": {"type": "boolean"},
                        "created_at": {"type": "number"},
                        "expires_at": {"type": "number"},
                        "last_used_at": {"type": "number"},
                    },
                },
                "GlobalSettings": {
                    "type": "object",
                    "properties": {
                        "wan_interface": {"type": "string", "example": "auto"},
                        "check_interval_seconds": {"type": "integer", "minimum": 2, "maximum": 120},
                        "probe_count": {"type": "integer", "minimum": 5, "maximum": 20},
                        "probe_interval_ms": {"type": "integer", "minimum": 200, "maximum": 1000},
                        "quality_window_seconds": {"type": "integer", "minimum": 60, "maximum": 1800},
                        "failure_threshold": {"type": "integer", "minimum": 1, "maximum": 10},
                        "recovery_threshold": {"type": "integer", "minimum": 1, "maximum": 10},
                        "fast_failover_enabled": {"type": "boolean"},
                        "max_acceptable_loss": {"type": "integer", "minimum": 5, "maximum": 90},
                        "critical_loss_percent": {"type": "integer", "minimum": 10, "maximum": 90},
                        "cooldown_seconds": {"type": "integer", "minimum": 10, "maximum": 600},
                        "min_hold_seconds": {"type": "integer", "minimum": 60, "maximum": 3600},
                        "switch_confirm_seconds": {"type": "integer", "minimum": 30, "maximum": 900},
                        "hysteresis_percent": {"type": "number", "minimum": 0, "maximum": 50},
                        "loss_penalty_weight": {"type": "integer", "minimum": 1, "maximum": 50},
                        "jitter_penalty_weight": {"type": "integer", "minimum": 0, "maximum": 10},
                        "priority_bias_ms": {"type": "integer", "minimum": 0, "maximum": 200},
                        "fast_probe_burst": {"type": "integer", "minimum": 1, "maximum": 10},
                        "target_probe_interval_seconds": {"type": "integer", "minimum": 5, "maximum": 3600},
                        "fast_liveness_interval_seconds": {"type": "integer", "minimum": 5, "maximum": 300},
                        "max_primary_latency_ms": {"type": "integer", "minimum": 50, "maximum": 1000},
                        "dsr_ct_sync_enabled": {"type": "boolean"},
                        "dsr_ct_sync_idle_seconds": {"type": "integer", "minimum": 60, "maximum": 86400},
                        "default_dsr_exit_engine": {
                            "type": "string",
                            "enum": ["haproxy", "kernel_tc"],
                            "default": "haproxy",
                        },
                        "default_failover_policy": {
                            "type": "string",
                            "enum": ["balanced", "outage_only", "threshold", "sticky_primary", "best_quality", "zero_loss"],
                        },
                        "default_failover_params": {"$ref": "#/components/schemas/FailoverPolicyParams"},
                    },
                },
                "FailoverPolicyParams": {
                    "type": "object",
                    "properties": {
                        "max_loss_pct": {"type": "number", "minimum": 0, "maximum": 99, "example": 20},
                        "max_latency_ms": {"type": "integer", "minimum": 0, "maximum": 5000, "example": 200},
                        "condition_mode": {"type": "string", "enum": ["or", "and"], "default": "or"},
                        "breach_confirm_seconds": {"type": "integer", "minimum": 0, "maximum": 600, "example": 30},
                        "recovery_confirm_seconds": {"type": "integer", "minimum": 0, "maximum": 600, "example": 30},
                        "outage_confirm_seconds": {"type": "integer", "minimum": 0, "maximum": 300, "example": 0},
                        "require_better_backup": {"type": "boolean", "default": True},
                        "flush_on_threshold_breach": {"type": "boolean", "default": False},
                    },
                },
            },
        },
        "paths": {
            "/api/login": {
                "post": {
                    "tags": ["Auth"],
                    "summary": "Authenticate with admin username & password",
                    "security": [],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["username", "password"],
                                    "properties": {
                                        "username": {"type": "string", "example": "admin"},
                                        "password": {"type": "string", "example": "StrongPassword!123"},
                                    },
                                }
                            }
                        },
                    },
                    "responses": {
                        "200": {"description": "Authenticated; returns session token & sets cookie"},
                        "401": {"description": "Invalid credentials"},
                        "429": {"description": "Brute-force lockout active"},
                    },
                }
            },
            "/api/logout": {
                "post": {
                    "tags": ["Auth"],
                    "summary": "Invalidate current session token",
                    "responses": {"200": {"description": "Logged out"}},
                }
            },
            "/api/me": {
                "get": {
                    "tags": ["Auth"],
                    "summary": "Inspect current authentication context (session or API key)",
                    "responses": {"200": {"description": "Authentication status, auth_type, username, scope"}},
                }
            },
            "/api/health": {
                "get": {
                    "tags": ["Services & System"],
                    "summary": "Lightweight health check (requires read scope)",
                    "responses": {"200": {"description": "Service healthy"}},
                }
            },
            "/api/status": {
                "get": {
                    "tags": ["Services & System"],
                    "summary": "Full dashboard snapshot (config, runtime state, system stats, services, traffic)",
                    "responses": {"200": {"description": "Complete system status"}},
                }
            },
            "/api/openapi.json": {
                "get": {
                    "tags": ["Services & System"],
                    "summary": "Retrieve OpenAPI 3.0.3 JSON specification",
                    "responses": {"200": {"description": "OpenAPI JSON document"}},
                }
            },
            "/api/api-keys": {
                "get": {
                    "tags": ["API Keys"],
                    "summary": "List configured API keys (admin scope)",
                    "responses": {"200": {"description": "Array of ApiKeyMetadata"}},
                },
                "post": {
                    "tags": ["API Keys"],
                    "summary": "Generate a new scoped API key (admin scope)",
                    "requestBody": {
                        "required": True,
                        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/ApiKeyCreate"}}},
                    },
                    "responses": {"201": {"description": "API key created; raw key returned once"}},
                },
            },
            "/api/api-keys/{id}": {
                "patch": {
                    "tags": ["API Keys"],
                    "summary": "Update API key name, scope, or enabled flag (admin scope)",
                    "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "responses": {"200": {"description": "API key updated"}, "404": {"description": "Key not found"}},
                },
                "delete": {
                    "tags": ["API Keys"],
                    "summary": "Revoke and delete an API key (admin scope)",
                    "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "responses": {"200": {"description": "API key deleted"}, "404": {"description": "Key not found"}},
                },
            },
            "/api/rules": {
                "get": {
                    "tags": ["Rules"],
                    "summary": "List forwarding rules with optional filters (read scope)",
                    "parameters": [
                        {"name": "category", "in": "query", "schema": {"type": "string"}},
                        {"name": "protocol", "in": "query", "schema": {"type": "string", "enum": ["tcp", "udp", "both"]}},
                        {"name": "type", "in": "query", "schema": {"type": "string"}},
                        {"name": "port", "in": "query", "schema": {"type": "integer"}},
                        {"name": "include_runtime", "in": "query", "schema": {"type": "boolean"}},
                    ],
                    "responses": {"200": {"description": "List of rules"}},
                },
                "post": {
                    "tags": ["Rules"],
                    "summary": "Create a new forwarding rule (write scope)",
                    "requestBody": {
                        "required": True,
                        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Rule"}}},
                    },
                    "responses": {
                        "201": {"description": "Rule created and synchronized"},
                        "400": {"description": "Validation error"},
                        "409": {"description": "Port/ID conflict"},
                    },
                },
            },
            "/api/rule": {
                "post": {
                    "tags": ["Rules"],
                    "summary": "Create or upsert a forwarding rule (write scope)",
                    "requestBody": {
                        "required": True,
                        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Rule"}}},
                    },
                    "responses": {"200": {"description": "Rule saved and synchronized"}},
                }
            },
            "/api/rules/{id}": {
                "get": {
                    "tags": ["Rules"],
                    "summary": "Get single rule details and runtime state (read scope)",
                    "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "responses": {"200": {"description": "Rule found"}, "404": {"description": "Rule not found"}},
                },
                "put": {
                    "tags": ["Rules"],
                    "summary": "Replace an existing forwarding rule (write scope)",
                    "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "requestBody": {
                        "required": True,
                        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Rule"}}},
                    },
                    "responses": {"200": {"description": "Rule replaced"}, "404": {"description": "Rule not found"}},
                },
                "patch": {
                    "tags": ["Rules"],
                    "summary": "Partially update fields of an existing rule (write scope)",
                    "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "requestBody": {
                        "required": True,
                        "content": {"application/json": {"schema": {"type": "object"}}},
                    },
                    "responses": {"200": {"description": "Rule updated"}, "404": {"description": "Rule not found"}},
                },
                "delete": {
                    "tags": ["Rules"],
                    "summary": "Delete a forwarding rule by ID or port (write scope)",
                    "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "responses": {"200": {"description": "Rule deleted"}},
                },
            },
            "/api/rules/bulk-edit/preview": {
                "post": {
                    "tags": ["Rules"],
                    "summary": "Dry-run preview for heterogeneous bulk edits across selected rules (write scope)",
                    "responses": {"200": {"description": "Preflight validation & diff preview"}, "400": {"description": "Invalid payload"}},
                }
            },
            "/api/rules/bulk-edit": {
                "post": {
                    "tags": ["Rules"],
                    "summary": "Atomically apply heterogeneous bulk edits across selected rules (write scope)",
                    "responses": {"200": {"description": "Bulk changes saved and synchronized"}, "409": {"description": "Strict validation conflict"}},
                }
            },
            "/api/rules/bulk-delete": {
                "post": {
                    "tags": ["Rules"],
                    "summary": "Delete multiple forwarding rules by ID (write scope)",
                    "responses": {"200": {"description": "Rules deleted"}},
                }
            },
            "/api/categories/rename": {
                "post": {
                    "tags": ["Rules"],
                    "summary": "Rename or merge a rule category across all matching rules (write scope)",
                    "responses": {
                        "200": {"description": "Category renamed or merged"},
                        "400": {"description": "Invalid category name"},
                        "404": {"description": "Source category not found"},
                        "409": {"description": "Target category exists when allow_merge is false"},
                    },
                }
            },
            "/api/rules/{id}/override": {
                "post": {
                    "tags": ["Rules"],
                    "summary": "Force specific priority or restore Auto Failover (0) (write scope)",
                    "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "responses": {"200": {"description": "Override applied"}},
                }
            },
            "/api/override": {
                "post": {
                    "tags": ["Rules"],
                    "summary": "Set priority override by rule_id in JSON body (write scope)",
                    "responses": {"200": {"description": "Override applied"}},
                }
            },
            "/api/override/batch": {
                "post": {
                    "tags": ["Rules"],
                    "summary": "Apply priority override across all rules (write scope)",
                    "responses": {"200": {"description": "Batch override applied"}},
                }
            },
            "/api/rules/{id}/destinations/{priority}/toggle": {
                "post": {
                    "tags": ["Rules"],
                    "summary": "Enable/disable a specific destination priority within a rule (write scope)",
                    "parameters": [
                        {"name": "id", "in": "path", "required": True, "schema": {"type": "string"}},
                        {"name": "priority", "in": "path", "required": True, "schema": {"type": "integer"}},
                    ],
                    "responses": {"200": {"description": "Destination toggled"}},
                }
            },
            "/api/rule/toggle-destination": {
                "post": {
                    "tags": ["Rules"],
                    "summary": "Toggle destination enabled state via body payload (write scope)",
                    "responses": {"200": {"description": "Destination toggled"}},
                }
            },
            "/api/sync": {
                "post": {
                    "tags": ["Rules"],
                    "summary": "Force immediate HAProxy/Nginx/NFTables ruleset sync & engine wakeup (write scope)",
                    "responses": {"200": {"description": "Rules synchronized"}},
                }
            },
            "/api/settings": {
                "get": {
                    "tags": ["Settings"],
                    "summary": "Read global failover & probing settings (read scope)",
                    "responses": {"200": {"description": "Global settings"}},
                },
                "put": {
                    "tags": ["Settings"],
                    "summary": "Replace global failover & probing settings (admin scope)",
                    "requestBody": {
                        "required": True,
                        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/GlobalSettings"}}},
                    },
                    "responses": {"200": {"description": "Settings saved"}},
                },
                "patch": {
                    "tags": ["Settings"],
                    "summary": "Partially update global failover & probing settings (admin scope)",
                    "requestBody": {
                        "required": True,
                        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/GlobalSettings"}}},
                    },
                    "responses": {"200": {"description": "Settings saved"}},
                },
            },
            "/api/test-target": {
                "post": {
                    "tags": ["Probing & Metrics"],
                    "summary": "Run live ICMP/L4 TCP probe or 50-packet loss test on a destination (write scope)",
                    "responses": {"200": {"description": "Probe result"}},
                }
            },
            "/api/test-loss": {
                "post": {
                    "tags": ["Probing & Metrics"],
                    "summary": "Run 50-probe ICMP ping & packet loss test (optional iface bind) and store in SQLite (write scope)",
                    "responses": {"200": {"description": "Loss measurement result"}},
                }
            },
            "/api/metrics/loss-history": {
                "get": {
                    "tags": ["Probing & Metrics"],
                    "summary": "Query 30-day packet loss & latency history (read scope)",
                    "responses": {"200": {"description": "Metrics history"}},
                }
            },
            "/api/metrics/trigger-round": {
                "post": {
                    "tags": ["Probing & Metrics"],
                    "summary": "Trigger immediate 50-probe round across all unique targets (write scope)",
                    "responses": {"200": {"description": "Round results"}},
                }
            },
            "/api/logs/switches": {
                "get": {
                    "tags": ["Probing & Metrics"],
                    "summary": "Retrieve recent automated failover switch decision events (read scope)",
                    "parameters": [
                        {"name": "rule_id", "in": "query", "schema": {"type": "string"}},
                        {"name": "limit", "in": "query", "schema": {"type": "integer", "default": 50}},
                    ],
                    "responses": {"200": {"description": "Switch events list"}},
                }
            },
            "/api/traffic/summary": {
                "get": {
                    "tags": ["Traffic"],
                    "summary": "Get bandwidth accounting summary (read scope)",
                    "parameters": [
                        {"name": "period", "in": "query", "schema": {"type": "string", "enum": ["24h", "7d", "30d", "12m"], "default": "24h"}},
                        {"name": "entity_type", "in": "query", "schema": {"type": "string"}},
                        {"name": "entity_id", "in": "query", "schema": {"type": "string"}},
                        {"name": "align_calendar", "in": "query", "schema": {"type": "boolean", "default": False}},
                    ],
                    "responses": {"200": {"description": "Traffic summary"}},
                }
            },
            "/api/traffic/timeseries": {
                "get": {
                    "tags": ["Traffic"],
                    "summary": "Get hourly/daily/monthly bandwidth time-series (read scope)",
                    "parameters": [
                        {"name": "period", "in": "query", "schema": {"type": "string", "enum": ["24h", "7d", "30d", "12m"], "default": "24h"}},
                        {"name": "entity_type", "in": "query", "schema": {"type": "string"}},
                        {"name": "entity_id", "in": "query", "schema": {"type": "string"}},
                        {"name": "fill_gaps", "in": "query", "schema": {"type": "boolean", "default": False}},
                    ],
                    "responses": {"200": {"description": "Traffic timeseries"}},
                }
            },
            "/api/traffic/reset": {
                "post": {
                    "tags": ["Traffic"],
                    "summary": "Reset billing cycle counter or wipe entity history (write scope)",
                    "responses": {"200": {"description": "Counter reset"}},
                }
            },
            "/api/import/discover": {
                "get": {
                    "tags": ["Import & Backup"],
                    "summary": "Discover unmanaged HAProxy/Nginx/NFTables rules on host (read scope)",
                    "responses": {"200": {"description": "Discovered rules"}},
                }
            },
            "/api/import/haproxy": {
                "post": {"tags": ["Import & Backup"], "summary": "Import discovered HAProxy rules (write scope)", "responses": {"200": {"description": "Imported"}}}
            },
            "/api/import/nftables": {
                "post": {"tags": ["Import & Backup"], "summary": "Import discovered NFTables rules (write scope)", "responses": {"200": {"description": "Imported"}}}
            },
            "/api/import/all": {
                "post": {"tags": ["Import & Backup"], "summary": "Import all discovered relay rules (write scope)", "responses": {"200": {"description": "Imported"}}}
            },
            "/api/config/export": {
                "get": {
                    "tags": ["Import & Backup"],
                    "summary": "Export sanitized configuration JSON backup (read scope)",
                    "responses": {"200": {"description": "Sanitized backup JSON"}},
                }
            },
            "/api/config/import": {
                "post": {
                    "tags": ["Import & Backup"],
                    "summary": "Import configuration JSON in merge or replace mode (write scope)",
                    "responses": {"200": {"description": "Configuration imported"}},
                }
            },
            "/api/services/status": {
                "get": {"tags": ["Services & System"], "summary": "Get relay engines installation & active state (read scope)", "responses": {"200": {"description": "Services status"}}}
            },
            "/api/services/restart": {
                "post": {"tags": ["Services & System"], "summary": "Reload or restart relay/web/engine services (admin scope)", "responses": {"200": {"description": "Action executed"}}}
            },
            "/api/network/interfaces": {
                "get": {"tags": ["Services & System"], "summary": "Inspect WAN IPs and tunnel interfaces (read scope)", "responses": {"200": {"description": "Network topology"}}}
            },
            "/api/system/version": {
                "get": {"tags": ["Services & System"], "summary": "Get installed & remote version status (read scope)", "responses": {"200": {"description": "Version info"}}}
            },
            "/api/system/update/transports": {
                "get": {"tags": ["Services & System"], "summary": "Discover update transport options (read scope)", "responses": {"200": {"description": "Available transports"}}},
                "post": {"tags": ["Services & System"], "summary": "Configure update transport mode (admin scope)", "responses": {"200": {"description": "Transport saved"}}},
            },
            "/api/system/update/auto": {
                "get": {"tags": ["Services & System"], "summary": "Get automatic update schedule configuration & state (read scope)", "responses": {"200": {"description": "Auto-update state"}}},
                "post": {"tags": ["Services & System"], "summary": "Enable/disable automatic updates and set hourly interval (admin scope)", "responses": {"200": {"description": "Auto-update settings saved"}}},
            },
            "/api/system/update": {
                "post": {"tags": ["Services & System"], "summary": "Trigger asynchronous system update (admin scope)", "responses": {"200": {"description": "Update started"}}}
            },
            "/api/system/update/status": {
                "get": {"tags": ["Services & System"], "summary": "Poll system update status & logs (read scope)", "responses": {"200": {"description": "Update status"}}}
            },
            "/api/system/optimize": {
                "get": {"tags": ["Services & System"], "summary": "Inspect live kernel & network tuning status and conflicts (read scope)", "responses": {"200": {"description": "Kernel optimization telemetry"}}},
                "post": {"tags": ["Services & System"], "summary": "Apply ESP/DSR-safe kernel & BBR tuning with optional cleanup reset (admin scope)", "responses": {"200": {"description": "Tuning applied"}}}
            },
            "/api/system/spoof-test/status": {
                "get": {"tags": ["Services & System"], "summary": "Inspect local DSR readiness and UDP spoof test listener state (read scope)", "responses": {"200": {"description": "Spoof test readiness & listener status"}}}
            },
            "/api/system/spoof-test/listen": {
                "post": {"tags": ["Services & System"], "summary": "Start or stop temporary UDP receiver for Spoof/DSR egress verification (admin scope)", "responses": {"200": {"description": "Listener updated"}}}
            },
            "/api/system/spoof-test/run": {
                "post": {"tags": ["Services & System"], "summary": "Run control vs spoofed UDP egress test against peer listener (admin scope)", "responses": {"200": {"description": "Spoof/DSR capability verdict"}}}
            },
            "/api/system/transport-test/run": {
                "post": {"tags": ["Services & System"], "summary": "Test underlay ICMP vs TCP stability, active tunnels, and DSR return-path BCP38 survival (admin scope)", "responses": {"200": {"description": "Transport & DSR capability report"}}}
            },
            "/api/security/credentials": {
                "post": {"tags": ["Auth"], "summary": "Update admin username/password (admin scope)", "responses": {"200": {"description": "Credentials updated"}}}
            },
            "/api/security/panel": {
                "post": {"tags": ["Auth"], "summary": "Update web panel listening port & secret path (admin scope)", "responses": {"200": {"description": "Panel access updated"}}}
            },
            "/api/nodes": {
                "get": {"tags": ["Nodes"], "summary": "List Primary and registered remote SSH nodes with hardware profiles (read scope)", "responses": {"200": {"description": "Nodes list"}}},
                "post": {"tags": ["Nodes"], "summary": "Connect, enroll Ed25519 SSH key, profile hardware, and register remote node with optional SOCKS5 proxy fallback (admin scope)", "responses": {"201": {"description": "Node registered"}}},
            },
            "/api/nodes/test": {
                "post": {"tags": ["Nodes"], "summary": "Test SSH login and probe remote node hardware/capabilities without saving, supporting optional SOCKS5 proxy fallback (admin scope)", "responses": {"200": {"description": "SSH test & profile result"}}},
            },
            "/api/nodes/{id}": {
                "patch": {"tags": ["Nodes"], "summary": "Update remote SSH node metadata, fallback credentials, or SOCKS5 proxy fallback (clear_socks5_proxy) (admin scope)", "responses": {"200": {"description": "Node updated"}}},
                "delete": {"tags": ["Nodes"], "summary": "Remove a registered remote SSH node (admin scope)", "responses": {"200": {"description": "Node deleted"}}},
            },
            "/api/nodes/{id}/refresh": {
                "post": {"tags": ["Nodes"], "summary": "Re-probe SSH reachability and hardware/kernel capabilities (admin scope)", "responses": {"200": {"description": "Node refreshed"}}},
            },
            "/api/nodes/{id}/test-ssh": {
                "post": {"tags": ["Nodes"], "summary": "Test live SSH connectivity, RTT latency, Direct/SOCKS5 path, and root access for a saved node (admin scope)", "responses": {"200": {"description": "SSH diagnostic test result"}}},
            },
            "/api/tunnels": {
                "get": {"tags": ["Tunnels"], "summary": "Discover and pair managed & pre-existing tunnels across all nodes (read scope)", "responses": {"200": {"description": "Discovered tunnels & node status"}}},
                "post": {"tags": ["Tunnels"], "summary": "Queue asynchronous two-node tunnel deployment with automatic rollback (write scope)", "responses": {"202": {"description": "Deployment job started"}}},
            },
            "/api/tunnels/recommend": {
                "post": {"tags": ["Tunnels"], "summary": "Compute hardware-aware tunnel parameters and pre-flight warnings (read scope)", "responses": {"200": {"description": "Recommended configuration"}}},
            },
            "/api/tunnels/jobs/{job_id}": {
                "get": {"tags": ["Tunnels"], "summary": "Poll live step-by-step tunnel deployment progress (read scope)", "responses": {"200": {"description": "Job status"}}},
            },
            "/api/tunnels/action": {
                "post": {"tags": ["Tunnels"], "summary": "Start, stop, restart, rebuild/recreate, optimize/upgrade, or delete tunnel endpoints (write scope)", "responses": {"200": {"description": "Action completed"}}},
            },
            "/api/tunnels/test": {
                "post": {"tags": ["Tunnels"], "summary": "Run control-plane, ICMP latency/loss, and PMTU fragmentation diagnostics (write scope)", "responses": {"200": {"description": "Diagnostic report"}}},
            },
            "/api/tunnels/speedtest": {
                "post": {"tags": ["Tunnels"], "summary": "Queue asynchronous bidirectional TCP & UDP throughput, jitter, and packet-loss benchmark between two servers (write scope)", "responses": {"202": {"description": "Speed test job started"}}},
            },
            "/api/tunnels/ookla": {
                "post": {"tags": ["Tunnels"], "summary": "Queue official Ookla Speedtest CLI benchmark on 1 or 2 server nodes (Download, Upload, Ping, Jitter & result URL) (write scope)", "responses": {"202": {"description": "Ookla speed test job started"}}},
            },
            "/api/tunnels/xhttp-link": {
                "post": {"tags": ["Tunnels"], "summary": "Build VLESS/XHTTP split-upload URI and Xray JSON client profile (read scope)", "responses": {"200": {"description": "Generated client URI and JSON profile"}}},
            },
            "/api/dsr-routing/fleet": {
                "get": {"tags": ["DSR Routing"], "summary": "Discover detour* interfaces, proto 53 routes, nft spoof counters, and routing loops across SSH nodes (read scope)", "responses": {"200": {"description": "DSR detour fleet snapshot"}}},
            },
            "/api/dsr-routing/test": {
                "post": {"tags": ["DSR Routing"], "summary": "Test an IPv4 IP or CIDR (e.g., 198.51.100.1) across ready nodes for egress interface, transit hops, DE-CIX/Delta detection, and ss health (read scope)", "responses": {"200": {"description": "Multi-node target diagnostic report"}}},
            },
            "/api/dsr-routing/scan": {
                "post": {"tags": ["DSR Routing"], "summary": "Scan active ss sockets across ready nodes to rank problematic /16 prefixes (read scope)", "responses": {"200": {"description": "Ranked problematic /16 prefixes"}}},
            },
            "/api/dsr-routing/routes": {
                "post": {"tags": ["DSR Routing"], "summary": "Apply a proto 53 IPv4 detour route (e.g., 198.51.100.0/24) after Zero-Loop preflight check (write scope; 409 on loop conflict)", "responses": {"200": {"description": "Routes applied"}, "409": {"description": "Routing loop detected"}}},
            },
            "/api/dsr-routing/routes/delete": {
                "post": {"tags": ["DSR Routing"], "summary": "Delete a proto 53 IPv4 detour route across selected or all online nodes (write scope)", "responses": {"200": {"description": "Routes removed"}}},
            },
            "/api/dsr-routing/rollback": {
                "post": {"tags": ["DSR Routing"], "summary": "Flush proto 53 detour routes on selected or all detour-ready nodes (admin scope)", "responses": {"200": {"description": "Rollback completed"}}},
            },
            "/api/dsr-routing/snapshot": {
                "post": {"tags": ["DSR Routing"], "summary": "Save or re-apply persisted proto 53 detour snapshot across ready nodes (write scope)", "responses": {"200": {"description": "Snapshot saved or applied"}}},
            },
        },
    }
