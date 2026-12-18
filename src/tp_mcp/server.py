"""MCP Server implementation for TrainingPeaks."""

import asyncio
import json
import logging
import os
import sys
from typing import Any

from mcp.server import Server, ServerRequestContext
from mcp.server.stdio import stdio_server
from mcp.types import (
    CallToolRequestParams,
    CallToolResult,
    ListResourcesResult,
    ListToolsResult,
    PaginatedRequestParams,
    ReadResourceRequestParams,
    ReadResourceResult,
    Resource,
    TextContent,
    TextResourceContents,
    Tool,
    ToolAnnotations,
)

from tp_mcp import __version__, apps
from tp_mcp.auth import get_credential_async, validate_auth
from tp_mcp.client.context import athlete_override
from tp_mcp.tools import (
    tp_add_athletes_to_group,
    tp_add_note_comment,
    tp_add_workout_comment,
    tp_analyze_workout,
    tp_apply_training_plan,
    tp_auth_status,
    tp_copy_workout,
    tp_create_availability,
    tp_create_equipment,
    tp_create_event,
    tp_create_group,
    tp_create_library,
    tp_create_library_item,
    tp_create_note,
    tp_create_strength_workout,
    tp_create_workout,
    tp_create_workouts_batch,
    tp_create_zones,
    tp_delete_availability,
    tp_delete_equipment,
    tp_delete_event,
    tp_delete_group,
    tp_delete_library,
    tp_delete_note,
    tp_delete_strength_workout,
    tp_delete_workout,
    tp_delete_workout_file,
    tp_download_workout_file,
    tp_get_athlete_settings,
    tp_get_atp,
    tp_get_availability,
    tp_get_equipment,
    tp_get_events,
    tp_get_fitness,
    tp_get_focus_event,
    tp_get_libraries,
    tp_get_library_item,
    tp_get_library_items,
    tp_get_metrics,
    tp_get_next_event,
    tp_get_note,
    tp_get_note_comments,
    tp_get_nutrition,
    tp_get_peaks,
    tp_get_pool_length_settings,
    tp_get_profile,
    tp_get_strength_library_template,
    tp_get_strength_library_templates,
    tp_get_strength_summary,
    tp_get_strength_workout,
    tp_get_strength_workouts,
    tp_get_training_plan,
    tp_get_training_plan_workouts,
    tp_get_weekly_summary,
    tp_get_workout,
    tp_get_workout_comments,
    tp_get_workout_note,
    tp_get_workout_prs,
    tp_get_workout_types,
    tp_get_workouts,
    tp_get_zone_methods,
    tp_list_athletes,
    tp_list_athletes_in_group,
    tp_list_groups,
    tp_list_notes,
    tp_list_training_plans,
    tp_log_metrics,
    tp_pair_workout,
    tp_refresh_auth,
    tp_remove_athletes_from_group,
    tp_rename_group,
    tp_reorder_workouts,
    tp_schedule_library_workout,
    tp_search_exercises,
    tp_set_workout_note,
    tp_unpair_workout,
    tp_update_equipment,
    tp_update_event,
    tp_update_ftp,
    tp_update_hr_zones,
    tp_update_library_item,
    tp_update_note,
    tp_update_nutrition,
    tp_update_speed_zones,
    tp_update_strength_workout,
    tp_update_workout,
    tp_upload_workout_file,
    tp_validate_structure,
)
from tp_mcp.tools.events import EVENT_TYPES
from tp_mcp.tools.workouts import SPORT_TYPE_MAP

# Configure logging to stderr (stdout is used for MCP protocol)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger("tp-mcp")

# The Server instance is constructed at the bottom of this module - SDK v2
# takes handlers as constructor parameters, so they must exist first.

STRUCTURE_DESCRIPTION = (
    "Interval structure as a JSON object or string."
    ' Format: {"steps": [...], "primaryIntensityMetric":'
    ' "percentOfFtp"|"percentOfThresholdHr"|"percentOfThresholdPace"}.'
    " Each step is either a single interval or a repetition block."
    ' SINGLE STEP: {"name": "Endurance", "duration_seconds": 1200,'
    ' "intensity_min": 65, "intensity_max": 75,'
    ' "intensityClass": "active"}.'
    ' REPETITION BLOCK: {"type": "repetition", "reps": 5, "steps": ['
    '{"name": "VO2max", "duration_seconds": 180,'
    ' "intensity_min": 106, "intensity_max": 120,'
    ' "intensityClass": "active"},'
    ' {"name": "Spin", "duration_seconds": 180,'
    ' "intensity_min": 40, "intensity_max": 50,'
    ' "intensityClass": "rest"}]}.'
    " FOR MULTIPLE SETS separated by longer recovery, alternate"
    " repetition blocks with single rest steps:"
    ' [{"type": "repetition", "reps": 4, "steps": [...]},'
    ' {"name": "Block Recovery", "duration_seconds": 600,'
    ' "intensity_min": 45, "intensity_max": 55,'
    ' "intensityClass": "rest"},'
    ' {"type": "repetition", "reps": 4, "steps": [...]}].'
    " intensityClass values: warmUp, active (work intervals),"
    " rest (all recovery), coolDown, other."
    " Intensity values are % of threshold (FTP/HR/pace)."
    " Optional per-step: cadence_min, cadence_max (rpm)."
)
RAW_STRUCTURE_DESCRIPTION = (
    "Native TrainingPeaks structured workout payload in builder format. "
    "Use this only when you already have a TP structure object with keys like "
    "structure, polyline, primaryLengthMetric, primaryIntensityMetric, and "
    "primaryIntensityTargetOrRange."
)
WORKOUT_FEELING_DESCRIPTION = "TrainingPeaks feeling value (0-10)."
WORKOUT_RPE_DESCRIPTION = "Rating of perceived exertion (RPE), 0-10."


# ---------------------------------------------------------------------------
# Tool definitions
# ---------------------------------------------------------------------------
TOOLS = [
    # --- Auth & Profile ---
    Tool(
        name="tp_auth_status",
        description="Check auth status. Use only when other tools return auth errors.",
        input_schema={"type": "object", "properties": {}, "required": []},
    ),
    Tool(
        name="tp_get_profile",
        description="Get athlete profile. Rarely needed - other tools work without it.",
        input_schema={"type": "object", "properties": {}, "required": []},
    ),
    Tool(
        name="tp_refresh_auth",
        description="Refresh auth by extracting cookie from user's browser. Use when other tools return auth errors.",
        input_schema={
            "type": "object",
            "properties": {
                "browser": {
                    "type": "string",
                    "enum": ["auto", "chrome", "firefox", "safari", "edge"],
                    "description": "Browser to extract from. Use 'auto' to try all.",
                    "default": "auto",
                },
            },
            "required": [],
        },
    ),
    # --- Workouts ---
    Tool(
        name="tp_get_workouts",
        description=(
            "List workouts in date range. Query only days needed. Max 90 days. "
            "Does NOT include strength-builder gym workouts — use "
            "tp_get_strength_workouts for those."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "start_date": {"type": "string", "description": "YYYY-MM-DD"},
                "end_date": {"type": "string", "description": "YYYY-MM-DD"},
                "type": {
                    "type": "string",
                    "enum": ["all", "planned", "completed"],
                    "description": "Filter: all, planned, or completed",
                    "default": "all",
                },
            },
            "required": ["start_date", "end_date"],
        },
    ),
    Tool(
        name="tp_get_workout",
        description="Get workout details by ID. Use after tp_get_workouts.",
        input_schema={
            "type": "object",
            "properties": {
                "workout_id": {"type": "string", "description": "Workout ID"},
            },
            "required": ["workout_id"],
        },
    ),
    Tool(
        name="tp_create_workout",
        description=(
            "Create a planned workout with optional simplified interval structure "
            "or native TrainingPeaks structured_workout payload. Duration is "
            "auto-computed only from simplified structure when not provided."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS"},
                "sport": {"type": "string", "enum": list(SPORT_TYPE_MAP.keys())},
                "title": {"type": "string", "description": "Workout title"},
                "duration_minutes": {
                    "type": "number",
                    "description": "Planned duration in minutes (optional if structure provided)",
                },
                "description": {"type": "string", "description": "Optional description"},
                "distance_km": {"type": "number", "description": "Optional distance in km"},
                "tss_planned": {"type": "number", "description": "Optional planned TSS"},
                "structure": {
                    "type": ["object", "string"],
                    "description": STRUCTURE_DESCRIPTION,
                },
                "structured_workout": {
                    "type": "object",
                    "description": RAW_STRUCTURE_DESCRIPTION,
                },
                "subtype_id": {
                    "type": "integer",
                    "description": "Workout subtype ID from tp_get_workout_types",
                },
                "tags": {"type": "string", "description": "Optional comma-separated tags"},
                "feeling": {"type": "integer", "description": WORKOUT_FEELING_DESCRIPTION},
                "rpe": {"type": "integer", "description": WORKOUT_RPE_DESCRIPTION},
                "is_hidden": {
                    "type": "boolean",
                    "description": "Whether to hide the workout",
                    "default": False,
                },
            },
            "required": ["date", "sport", "title"],
        },
    ),
    # --- LOCAL PATCH (羅教練 2026/08/21): tp_create_workouts_batch ----------
    Tool(
        name="tp_create_workouts_batch",
        description=(
            "Create a whole week of planned workouts in ONE call, then read each "
            "one back. Prefer this over repeated tp_create_workout when building "
            "more than two workouts for the same athlete. Every row is "
            "syntax-checked before anything is written, so a bad payload creates "
            "nothing. Returns landed-value proof per workout plus a readback "
            "block shaped for validate_week.py. Never retries on timeout — an "
            "uncertain row is reported, not resent. Does not create "
            "Strength-Builder gym workouts (use tp_create_strength_workout)."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "athlete": {"type": "string", "description": "Target athlete name or ID (coach accounts)"},
                "workouts": {
                    "type": "array",
                    "description": (
                        "Workouts to create. Each item takes the same fields as "
                        "tp_create_workout (date, sport, title, description, "
                        "structured_workout, tss_planned, duration_minutes, …)."
                    ),
                    "items": {"type": "object"},
                },
                "expect_athlete_name": {
                    "type": "string",
                    "description": (
                        "Safety check. If this does not match the resolved athlete, "
                        "the whole batch is rejected and nothing is created."
                    ),
                },
                "dry_run": {
                    "type": "boolean",
                    "description": "Validate and identity-check only; create nothing.",
                    "default": False,
                },
                "on_error": {
                    "type": "string",
                    "enum": ["stop", "continue"],
                    "description": "Stop at the first failure (default) or keep going.",
                    "default": "stop",
                },
                "skip_if_exists": {
                    "type": "boolean",
                    "description": (
                        "Skip a workout when same day + sport + title already exists, "
                        "making a re-run of the same payload safe after an interruption."
                    ),
                    "default": True,
                },
                "readback": {
                    "type": "boolean",
                    "description": "Re-read each created workout and return landed values.",
                    "default": True,
                },
                "readback_save_to": {
                    "type": "string",
                    "description": (
                        "Optional absolute path ON THE MACHINE RUNNING THIS SERVER. "
                        "Writes the readback block there (ready for validate_week.py) "
                        "and returns only the path, keeping a full week of polylines "
                        "out of context."
                    ),
                },
                "readback_week_start": {
                    "type": "string",
                    "description": (
                        "YYYY-MM-DD. With readback_week_end, readback_save_to gets the "
                        "WHOLE week (via lo_get_week_for_validate) instead of only the "
                        "rows just created — week-level rules (R6/R14/R45) read a "
                        "partial file as false FAILs."
                    ),
                },
                "readback_week_end": {"type": "string", "description": "YYYY-MM-DD"},
                "target_tss": {
                    "type": "string",
                    "description": (
                        "e.g. '470-515': with a whole-week readback, returns "
                        "week_load {tri_tss, in_range, gap}."
                    ),
                },
                "payload_file": {
                    "type": "string",
                    "description": (
                        "FORK: absolute path (ON THE MACHINE RUNNING THIS SERVER) to a "
                        "JSON file produced by `tp_build.py --week` (keys: workouts, "
                        "expect_athlete_name, dry_run, on_error, skip_if_exists, readback, "
                        "readback_save_to, readback_week_start/end, target_tss). "
                        "Values from the file are used unless the same argument is "
                        "passed explicitly. Lets a whole week (polylines included) "
                        "stay out of the model context."
                    ),
                },
            },
            "required": [],
        },
    ),
    Tool(
        name="tp_update_workout",
        description=(
            "Update fields of an existing workout. Supports the same simplified "
            "interval structure format as tp_create_workout plus an optional native "
            "structured_workout payload, then fetches existing, merges, and saves."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "workout_id": {"type": "string", "description": "Workout ID"},
                "sport": {"type": "string", "enum": list(SPORT_TYPE_MAP.keys())},
                "subtype_id": {"type": "integer"},
                "title": {"type": "string"},
                "description": {"type": "string"},
                "date": {"type": "string", "description": "YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS"},
                "duration_minutes": {"type": "number"},
                "distance_km": {"type": "number"},
                "tss_planned": {"type": "number"},
                "tags": {"type": "string"},
                "athlete_comment": {"type": "string"},
                "coach_comment": {"type": "string"},
                "feeling": {"type": "integer", "description": WORKOUT_FEELING_DESCRIPTION},
                "rpe": {"type": "integer", "description": WORKOUT_RPE_DESCRIPTION},
                "is_hidden": {
                    "type": "boolean",
                    "description": "Whether to hide the workout"
                },
                "structure": {
                    "type": ["object", "string"],
                    "description": STRUCTURE_DESCRIPTION,
                },
                "structured_workout": {
                    "type": "object",
                    "description": RAW_STRUCTURE_DESCRIPTION,
                },
            },
            "required": ["workout_id"],
        },
    ),
    Tool(
        name="tp_delete_workout",
        description=(
            "Permanently delete a workout from the calendar - irreversible, applies to planned and completed "
            "workouts alike. Workout ID from tp_get_workouts."
        ),
        input_schema={
            "type": "object",
            "properties": {"workout_id": {"type": "string"}},
            "required": ["workout_id"],
        },
    ),
    Tool(
        name="tp_copy_workout",
        description="Copy a workout to a new date. Copies structure, description, planned fields.",
        input_schema={
            "type": "object",
            "properties": {
                "workout_id": {"type": "string", "description": "Source workout ID"},
                "target_date": {"type": "string", "description": "YYYY-MM-DD"},
                "title": {"type": "string", "description": "Optional title override"},
            },
            "required": ["workout_id", "target_date"],
        },
    ),
    Tool(
        name="tp_reorder_workouts",
        description=(
            "Reorder the workouts displayed on a single day. Pass every workout ID for that day (from "
            "tp_get_workouts) in the desired order. Changes display order only - dates and content untouched."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "workout_ids": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "Workout IDs in desired display order",
                },
            },
            "required": ["workout_ids"],
        },
    ),
    Tool(
        name="tp_unpair_workout",
        description=(
            "Unpair a workout. Detaches the completed workout file from the "
            "planned workout, creating two separate workouts. No data is lost."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "workout_id": {
                    "type": "string",
                    "description": "The ID of the paired workout to unpair.",
                },
            },
            "required": ["workout_id"],
        },
    ),
    Tool(
        name="tp_pair_workout",
        description=(
            "Pair a completed workout with a planned workout. Attaches the "
            "completed data to the planned workout, merging them into one."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "completed_workout_id": {
                    "type": "string",
                    "description": "The ID of the completed (actual) workout.",
                },
                "planned_workout_id": {
                    "type": "string",
                    "description": "The ID of the planned workout to pair with.",
                },
            },
            "required": ["completed_workout_id", "planned_workout_id"],
        },
    ),
    Tool(
        name="tp_get_workout_comments",
        description=(
            "List the comment thread on a workout (athlete and coach comments with author and timestamp). Workout "
            "ID from tp_get_workouts. For the private workout note use tp_get_workout_note."
        ),
        input_schema={
            "type": "object",
            "properties": {"workout_id": {"type": "string"}},
            "required": ["workout_id"],
        },
    ),
    Tool(
        name="tp_add_workout_comment",
        description=(
            "Append a comment to a workout's thread - visible to both athlete and coach. Repeating the call posts "
            "a duplicate. For a private note use tp_set_workout_note instead."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "workout_id": {"type": "string"},
                "comment": {"type": "string"},
            },
            "required": ["workout_id", "comment"],
        },
    ),
    Tool(
        name="tp_get_workout_note",
        description="Get the private workout note for a workout.",
        input_schema={
            "type": "object",
            "properties": {"workout_id": {"type": "string"}},
            "required": ["workout_id"],
        },
    ),
    Tool(
        name="tp_set_workout_note",
        description="Set or update the private workout note for a workout.",
        input_schema={
            "type": "object",
            "properties": {
                "workout_id": {"type": "string"},
                "note": {"type": "string", "description": "Private note text. Use empty string to clear."},
            },
            "required": ["workout_id", "note"],
        },
    ),
    # --- Workout Files ---
    Tool(
        name="tp_upload_workout_file",
        description="Upload a workout file (.fit, .tcx, .gpx) to an existing workout.",
        input_schema={
            "type": "object",
            "properties": {
                "workout_id": {"type": "string", "description": "Workout ID"},
                "file_path": {"type": "string", "description": "Path to file on disk"},
                "file_data_base64": {"type": "string", "description": "Base64-encoded file bytes"},
                "workout_day": {
                    "type": "string",
                    "description": "YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS. Auto-fetched if omitted.",
                },
            },
            "required": ["workout_id"],
        },
    ),
    Tool(
        name="tp_download_workout_file",
        description=(
            "Download a workout file by file_id."
            " Get file_id from tp_get_workout device_files/attachment_files."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "workout_id": {"type": "string", "description": "Workout ID"},
                "file_id": {"type": "string", "description": "File ID from tp_get_workout"},
                "output_path": {"type": "string", "description": "Directory or full path to save file"},
            },
            "required": ["workout_id", "file_id"],
        },
    ),
    Tool(
        name="tp_delete_workout_file",
        description="Delete a workout file by file_id. Get file_id from tp_get_workout device_files/attachment_files.",
        input_schema={
            "type": "object",
            "properties": {
                "workout_id": {"type": "string", "description": "Workout ID"},
                "file_id": {"type": "string", "description": "File ID from tp_get_workout"},
            },
            "required": ["workout_id", "file_id"],
        },
    ),
    Tool(
        name="tp_validate_structure",
        description=(
            "Validate workout interval structure without creating a workout."
            " Returns block count, duration, estimated IF/TSS."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "structure": {
                    "type": "string",
                    "description": (
                        "Structure JSON string to validate - same format"
                        " as the structure field in tp_create_workout."
                    ),
                },
            },
            "required": ["structure"],
        },
    ),
    # --- Analysis & Peaks ---
    Tool(
        name="tp_get_workout_prs",
        description=(
            "List personal records set during one completed workout. Returns an empty list when none. For an "
            "athlete's bests across a period use tp_get_peaks."
        ),
        input_schema={
            "type": "object",
            "properties": {"workout_id": {"type": "string"}},
            "required": ["workout_id"],
        },
    ),
    Tool(
        name="tp_get_peaks",
        description=(
            "Get an athlete's top performances for one sport and PR type over a period (days, default 90). Bike "
            "pr_type: power1min/5min/20min; Run: speed5K/10K/Half. For PRs from a single workout use "
            "tp_get_workout_prs."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "sport": {"type": "string", "enum": ["Bike", "Run"]},
                "pr_type": {"type": "string", "description": "Bike: power1min/5min/20min. Run: speed5K/10K/Half"},
                "days": {"type": "integer", "default": 3650},
            },
            "required": ["sport", "pr_type"],
        },
    ),
    Tool(
        name="tp_analyze_workout",
        description=(
            "Get workout analysis: metrics, zones, laps. Saves the full time series "
            "to a JSON file. `single_lap: true` in the response means the device "
            "recorded one lap, so per-segment review has to be reconstructed from "
            "the prescription — use lo_verify_intervals."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "workout_id": {"type": "string"},
                "detail": {
                    "type": "string", "enum": ["compact", "full"], "default": "compact",
                    "description": ("FORK: compact (default) = key totals + one row per lap "
                                    "(time, distance, pace, power, HR, cadence); full = everything incl. "
                                    "zones and every lap column."),
                },
                "save_to": {
                    "type": "string",
                    "description": (
                        "FORK: absolute path ON THE MACHINE RUNNING THIS SERVER for the "
                        "FULL dump, time series included. Without it the dump lands in "
                        "this process's tempdir, which nothing outside the server can "
                        "open. This is the tool's own save_to — it writes the time "
                        "series, unlike the generic dispatch-level save_to, which "
                        "writes the (deliberately time-series-free) return value."
                    ),
                },
                "split_km": {
                    "type": "number",
                    "description": (
                        "FORK: also return fixed-distance splits (e.g. 1 or 5) built from the "
                        "time series — pace, moving pace when there were stops, HR, power, "
                        "elevation gain/loss per split. For races recorded as one or a few laps "
                        "(race plans, PROC-41c marathon reviews)."
                    ),
                },
                "weather": {
                    "type": "boolean", "default": True,
                    "description": (
                        "FORK PROC-93b: attach `weather` (verdict, heat_level, humid, WBGT max, dew "
                        "point, correct_interpretation) from Open-Meteo history for outdoor GPS "
                        "sessions; indoor/Zwift ⇒ outdoor:false. Logs to heat_log. false to skip."
                    ),
                },
            },
            "required": ["workout_id"],
        },
    ),
    # --- Fitness & Summary ---
    Tool(
        name="tp_get_fitness",
        description="Get fitness/fatigue trend (CTL/ATL/TSB). Supports historical date ranges.",
        input_schema={
            "type": "object",
            "properties": {
                "days": {
                    "type": "integer", "default": 90,
                    "description": "Days from today. Ignored if dates provided.",
                },
                "start_date": {"type": "string", "description": "YYYY-MM-DD"},
                "end_date": {"type": "string", "description": "YYYY-MM-DD"},
            },
            "required": [],
        },
    ),
    Tool(
        name="tp_get_weekly_summary",
        description="Combined view of workouts + fitness for a week. Totals TSS, duration, end-of-week CTL/ATL/TSB.",
        input_schema={
            "type": "object",
            "properties": {
                "week_of": {
                    "type": "string",
                    "description": "Date in the target week (YYYY-MM-DD). Defaults to current.",
                },
            },
            "required": [],
        },
    ),
    Tool(
        name="tp_get_atp",
        description="Get Annual Training Plan - weekly TSS targets, training periods, races. Max 90 days.",
        input_schema={
            "type": "object",
            "properties": {
                "start_date": {"type": "string", "description": "YYYY-MM-DD"},
                "end_date": {"type": "string", "description": "YYYY-MM-DD"},
            },
            "required": ["start_date", "end_date"],
        },
    ),
    # --- Training Plans (multi-week Plan Store / "My Plans" — distinct from
    #     workout libraries and the ATP) ---
    Tool(
        name="tp_list_training_plans",
        description="List the coach's authored multi-week training plans (id, title, "
                    "weeks, workout count, total hours, category, price).",
        input_schema={"type": "object", "properties": {}, "required": []},
    ),
    Tool(
        name="tp_get_training_plan",
        description="Summary of one training plan: weeks, per-week duration/distance, "
                    "sport breakdown, description.",
        input_schema={
            "type": "object",
            "properties": {
                "plan_id": {"type": "integer", "description": "Plan id (from tp_list_training_plans)"},
            },
            "required": ["plan_id"],
        },
    ),
    Tool(
        name="tp_get_training_plan_workouts",
        description="All workouts of a training plan laid out by week/day "
                    "(sport, title, description, duration, TSS, has_structure).",
        input_schema={
            "type": "object",
            "properties": {
                "plan_id": {"type": "integer", "description": "Plan id"},
            },
            "required": ["plan_id"],
        },
    ),
    Tool(
        name="tp_apply_training_plan",
        description="Apply a training plan to an athlete's calendar from a start date "
                    "by copying each plan workout (with structure) to start_date + its "
                    "relative day. Targets the athlete given via the athlete parameter.",
        input_schema={
            "type": "object",
            "properties": {
                "plan_id": {"type": "integer", "description": "Plan id"},
                "start_date": {"type": "string", "description": "Calendar date for plan day 1 (YYYY-MM-DD)"},
                "athlete": {"type": "string", "description": "Target athlete name or ID (coach accounts)"},
            },
            "required": ["plan_id", "start_date"],
        },
    ),
    # --- Athlete Settings ---
    Tool(
        name="tp_get_athlete_settings",
        description=(
            "Get athlete account settings and profile fields (athlete type, linked coach, preferences, units). To "
            "change training values use lo_update_threshold_verified (FTP / pace / LTHR / resting & max HR, "
            "verified); pool length: lo_set_pool_length; roster-wide sanity check: lo_settings_audit. "
            "brief=true returns only name / birthday / country / coach and the thresholds (bike FTP, run power, "
            "run pace, CSS, LTHR) — about 0.5 KB instead of ~10 KB; use it for identity checks before building."
        ),
        input_schema={"type": "object", "properties": {
            "brief": {"type": "boolean", "default": False,
                      "description": "FORK: identity + thresholds only (no zone tables, no contact fields)."},
        }, "required": []},
    ),
    Tool(
        name="tp_update_ftp",
        description="Update FTP (power threshold) and rescale the matching power-zone "
                    "set, preserving its calculation method.",
        input_schema={
            "type": "object",
            "properties": {
                "ftp": {"type": "integer", "description": "FTP in watts"},
                "workout_type": {
                    "type": "string",
                    "enum": ["bike", "run", "xcski", "mtnbike", "rowing", "default"],
                    "default": "bike",
                    "description": "Which power set (FTP is cycling -> 'bike' default; "
                                   "falls back to default if absent)."},
            },
            "required": ["ftp"],
        },
    ),
    Tool(
        name="tp_update_hr_zones",
        description="Update heart rate zones.",
        input_schema={
            "type": "object",
            "properties": {
                "threshold_hr": {"type": "integer"},
                "max_hr": {"type": "integer"},
                "resting_hr": {"type": "integer"},
                "workout_type": {
                    "type": "string",
                    "enum": ["general", "bike", "run", "swim", "xcski", "mtnbike", "rowing"],
                    "default": "general"},
            },
            "required": [],
        },
    ),
    Tool(
        name="tp_update_speed_zones",
        description="Update run/swim pace zones.",
        input_schema={
            "type": "object",
            "properties": {
                "run_threshold_pace": {"type": "string", "description": "e.g. '4:30/km'"},
                "swim_threshold_pace": {"type": "string", "description": "e.g. '1:45/100m'"},
            },
            "required": [],
        },
    ),
    Tool(
        name="tp_create_zones",
        description=(
            "Create a NEW per-sport zone set for an athlete that has none for that "
            "sport (use tp_update_ftp/hr_zones/speed_zones to change an EXISTING "
            "set). Bands are computed by TrainingPeaks' calculator for the chosen "
            "method (see tp_get_zone_methods). Returns ZONES_EXIST if the set is "
            "already present, or TEST_BASED_METHOD for test-derived methods "
            "(Distance/Time) — those are set up via a test in the TP UI."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "metric": {"type": "string", "enum": ["power", "heartrate", "speed"]},
                "workout_type": {"type": "string",
                                 "description": "Sport for the set, e.g. bike/run/swim/xcski"},
                "calculation_method": {"type": "integer",
                                       "description": "Method int (see tp_get_zone_methods)"},
                "threshold": {"type": "number",
                              "description": "FTP watts (power) or LTHR bpm (heartrate)"},
                "pace": {"type": "string",
                         "description": "Threshold pace for speed, e.g. '4:30/km' / '1:45/100m'"},
                "max_hr": {"type": "integer"},
                "resting_hr": {"type": "integer"},
                "distance": {"type": "integer"},
            },
            "required": ["metric", "workout_type", "calculation_method"],
        },
    ),
    Tool(
        name="tp_update_nutrition",
        description="Update daily planned calories.",
        input_schema={
            "type": "object",
            "properties": {"planned_calories": {"type": "integer"}},
            "required": ["planned_calories"],
        },
    ),
    Tool(
        name="tp_get_pool_length_settings",
        description="Get pool length settings.",
        input_schema={"type": "object", "properties": {}, "required": []},
    ),
    # --- Health Metrics ---
    Tool(
        name="tp_log_metrics",
        description="Log health metrics (weight, HRV, sleep, steps, etc.) for a date.",
        input_schema={
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "YYYY-MM-DD"},
                "weight_kg": {"type": "number"},
                "pulse": {"type": "integer"},
                "hrv": {"type": "number"},
                "sleep_hours": {"type": "number"},
                "spo2": {"type": "number"},
                "steps": {"type": "integer"},
                "rmr": {"type": "integer"},
                "injury": {"type": "integer", "description": "1-10"},
            },
            "required": ["date"],
        },
    ),
    Tool(
        name="tp_get_metrics",
        description="Get health metrics for a date range. Default compact = one row per day (HRV, sleep, RHR, …).",
        input_schema={
            "type": "object",
            "properties": {
                "start_date": {"type": "string", "description": "YYYY-MM-DD"},
                "end_date": {"type": "string", "description": "YYYY-MM-DD"},
                "detail": {"type": "string", "enum": ["compact", "full"], "default": "compact",
                           "description": "FORK: compact daily table (default) or the raw metric records."},
            },
            "required": ["start_date", "end_date"],
        },
    ),
    Tool(
        name="tp_get_nutrition",
        description="Get nutrition data for a date range.",
        input_schema={
            "type": "object",
            "properties": {
                "start_date": {"type": "string", "description": "YYYY-MM-DD"},
                "end_date": {"type": "string", "description": "YYYY-MM-DD"},
            },
            "required": ["start_date", "end_date"],
        },
    ),
    # --- Equipment ---
    Tool(
        name="tp_get_equipment",
        description="List equipment (bikes, shoes).",
        input_schema={
            "type": "object",
            "properties": {
                "type": {"type": "string", "enum": ["bike", "shoe", "all"], "default": "all"},
            },
            "required": [],
        },
    ),
    Tool(
        name="tp_create_equipment",
        description=(
            "Add a bike or shoes to the athlete's equipment list. type is 'bike' or 'shoe'; bike-only fields are "
            "rejected on shoes. The API returns no ID on create - verify with tp_get_equipment afterwards."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "type": {"type": "string", "enum": ["bike", "shoe"]},
                "brand": {"type": "string"},
                "model": {"type": "string"},
                "notes": {"type": "string"},
                "date_of_purchase": {"type": "string", "description": "YYYY-MM-DD"},
                "starting_distance_km": {"type": "number"},
                "max_distance_km": {"type": "number"},
                "is_default": {"type": "boolean", "default": False},
                "wheels": {"type": "string", "description": "Bike only"},
                "crank_length_mm": {"type": "number", "description": "Bike only"},
            },
            "required": ["name", "type"],
        },
    ),
    Tool(
        name="tp_update_equipment",
        description="Update equipment details.",
        input_schema={
            "type": "object",
            "properties": {
                "equipment_id": {"type": "string"},
                "name": {"type": "string"},
                "brand": {"type": "string"},
                "model": {"type": "string"},
                "notes": {"type": "string"},
                "retired": {"type": "boolean"},
                "is_default": {"type": "boolean"},
                "max_distance_km": {"type": "number"},
                "wheels": {"type": "string"},
                "crank_length_mm": {"type": "number"},
            },
            "required": ["equipment_id"],
        },
    ),
    Tool(
        name="tp_delete_equipment",
        description="Delete equipment.",
        input_schema={
            "type": "object",
            "properties": {"equipment_id": {"type": "string"}},
            "required": ["equipment_id"],
        },
    ),
    # --- Events & Calendar ---
    Tool(
        name="tp_get_focus_event",
        description="Get the A-priority focus event with goals and results.",
        input_schema={"type": "object", "properties": {}, "required": []},
    ),
    Tool(
        name="tp_get_next_event",
        description="Get the nearest future planned event.",
        input_schema={"type": "object", "properties": {}, "required": []},
    ),
    Tool(
        name="tp_get_events",
        description="List events in a date range.",
        input_schema={
            "type": "object",
            "properties": {
                "start_date": {"type": "string", "description": "YYYY-MM-DD"},
                "end_date": {"type": "string", "description": "YYYY-MM-DD"},
            },
            "required": ["start_date", "end_date"],
        },
    ),
    Tool(
        name="tp_create_event",
        description="Create a race/event with priority (A/B/C) and CTL target.",
        input_schema={
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "date": {"type": "string", "description": "YYYY-MM-DD"},
                "event_type": {"type": "string", "enum": EVENT_TYPES},
                "priority": {"type": "string", "enum": ["A", "B", "C"]},
                "distance_km": {"type": "number"},
                "ctl_target": {"type": "number"},
                "description": {"type": "string"},
            },
            "required": ["name", "date"],
        },
    ),
    Tool(
        name="tp_update_event",
        description=(
            "Update fields on an existing race/event (name, date, priority, distance, description, attached "
            "workout legs). Only the provided fields change. Event ID from tp_get_events; events more than ~2 "
            "years from today cannot be resolved for update."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "event_id": {"type": "string"},
                "name": {"type": "string"},
                "date": {"type": "string"},
                "event_type": {"type": "string", "enum": EVENT_TYPES},
                "priority": {"type": "string", "enum": ["A", "B", "C"]},
                "distance_km": {"type": "number"},
                "ctl_target": {"type": "number"},
                "description": {"type": "string"},
                "workout_ids": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": (
                        "Workout IDs to attach to the event as its legs, in order "
                        "(e.g. swim, T1, bike, T2, run). Replaces the existing list."
                    ),
                },
            },
            "required": ["event_id"],
        },
    ),
    Tool(
        name="tp_delete_event",
        description=(
            "Permanently delete a race/event from the calendar - irreversible. Event ID from tp_get_events. "
            "Calendar workouts are separate: delete those with tp_delete_workout."
        ),
        input_schema={
            "type": "object",
            "properties": {"event_id": {"type": "string"}},
            "required": ["event_id"],
        },
    ),
    Tool(
        name="tp_create_note",
        description="Create a calendar note.",
        input_schema={
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "YYYY-MM-DD"},
                "title": {"type": "string"},
                "description": {"type": "string"},
            },
            "required": ["date", "title"],
        },
    ),
    Tool(
        name="tp_delete_note",
        description=(
            "Permanently delete a calendar note and its comment thread - irreversible. Note ID from "
            "tp_list_notes."
        ),
        input_schema={
            "type": "object",
            "properties": {"note_id": {"type": "string"}},
            "required": ["note_id"],
        },
    ),
    Tool(
        name="tp_get_note",
        description="Get a calendar note by ID.",
        input_schema={
            "type": "object",
            "properties": {"note_id": {"type": "string", "description": "Note ID"}},
            "required": ["note_id"],
        },
    ),
    Tool(
        name="tp_update_note",
        description="Update a calendar note. Provide at least one of: title, description, date, is_hidden.",
        input_schema={
            "type": "object",
            "properties": {
                "note_id": {"type": "string", "description": "Note ID"},
                "title": {"type": "string"},
                "description": {"type": "string"},
                "date": {"type": "string", "description": "YYYY-MM-DD"},
                "is_hidden": {"type": "boolean"},
            },
            "required": ["note_id"],
        },
    ),
    Tool(
        name="tp_get_note_comments",
        description="Get all comments on a calendar note.",
        input_schema={
            "type": "object",
            "properties": {"note_id": {"type": "string", "description": "Note ID"}},
            "required": ["note_id"],
        },
    ),
    Tool(
        name="tp_add_note_comment",
        description=(
            "Append a comment to a calendar note's thread. Repeating the call posts a duplicate. Note ID from "
            "tp_list_notes or tp_create_note."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "note_id": {"type": "string", "description": "Note ID"},
                "comment": {"type": "string", "description": "Comment text"},
            },
            "required": ["note_id", "comment"],
        },
    ),
    Tool(
        name="tp_list_notes",
        description="List calendar notes for a date range.",
        input_schema={
            "type": "object",
            "properties": {
                "start_date": {"type": "string", "description": "Start date (YYYY-MM-DD)"},
                "end_date": {"type": "string", "description": "End date (YYYY-MM-DD)"},
            },
            "required": ["start_date", "end_date"],
        },
    ),
    Tool(
        name="tp_get_availability",
        description="Get availability entries for a date range.",
        input_schema={
            "type": "object",
            "properties": {
                "start_date": {"type": "string", "description": "YYYY-MM-DD"},
                "end_date": {"type": "string", "description": "YYYY-MM-DD"},
            },
            "required": ["start_date", "end_date"],
        },
    ),
    Tool(
        name="tp_create_availability",
        description=(
            "Mark a date range as unavailable for training (or limited to certain sports). limited=false means "
            "fully unavailable; with limited=true, sport_types lists the sports that REMAIN available. Returns "
            "availability_id, needed for tp_delete_availability."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "start_date": {"type": "string", "description": "YYYY-MM-DD"},
                "end_date": {"type": "string", "description": "YYYY-MM-DD"},
                "limited": {"type": "boolean", "default": False},
                "sport_types": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "If limited, sports that REMAIN available — names (e.g. 'Run') or TP sport-type ids",
                },
                "description": {
                    "type": "string",
                    "description": "Optional short label shown on the calendar entry",
                },
            },
            "required": ["start_date", "end_date"],
        },
    ),
    Tool(
        name="tp_delete_availability",
        description=(
            "Remove an availability entry so those dates become plannable again. availability_id from "
            "tp_get_availability or the create response."
        ),
        input_schema={
            "type": "object",
            "properties": {"availability_id": {"type": "string"}},
            "required": ["availability_id"],
        },
    ),
    # --- Workout Types ---
    Tool(
        name="tp_get_workout_types",
        description="List all sport types and subtypes with IDs. Use to find subtype_id for create/update.",
        input_schema={"type": "object", "properties": {}, "required": []},
    ),
    # --- Zone Calculation Methods ---
    Tool(
        name="tp_get_zone_methods",
        description=(
            "List available zone-calculation methods per metric (power / heartrate "
            "/ speed), each with its zone count and zone labels. TP has no method-"
            "names endpoint and settings store only an opaque method int; this "
            "probes the zone calculator (read-only) to fingerprint each method by "
            "its zone labels. `derives_threshold` marks methods that derive the "
            "threshold from a (field-)test, so a direct threshold can't be set. "
            "Coach-scoped (uses your own user), not athlete-specific."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "metric": {
                    "type": "string",
                    "enum": ["power", "heartrate", "speed"],
                    "description": "Limit to one metric. Omit to list all three.",
                }
            },
            "required": [],
        },
    ),
    # --- Workout Library ---
    Tool(
        name="tp_get_libraries",
        description="List workout library folders.",
        input_schema={"type": "object", "properties": {}, "required": []},
    ),
    Tool(
        name="tp_get_library_items",
        description=(
            "List the workout templates in one library (slim listing). library_id from tp_get_libraries. For a "
            "template's full interval structure use tp_get_library_item. Does NOT include strength-builder "
            "templates — use tp_get_strength_library_templates for those."
        ),
        input_schema={
            "type": "object",
            "properties": {"library_id": {"type": "string"}},
            "required": ["library_id"],
        },
    ),
    Tool(
        name="tp_get_library_item",
        description=(
            "Get one workout template in full, including its interval structure - use before "
            "tp_schedule_library_workout or when reusing structure. IDs from tp_get_library_items."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "library_id": {"type": "string"},
                "item_id": {"type": "string"},
            },
            "required": ["library_id", "item_id"],
        },
    ),
    Tool(
        name="tp_create_library",
        description=(
            "Create an empty workout library (a folder for reusable templates). Returns library_id; add templates "
            "with tp_create_library_item."
        ),
        input_schema={
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
        },
    ),
    Tool(
        name="tp_delete_library",
        description=(
            "Permanently delete a library AND every template inside it - irreversible, and there is no per- "
            "template delete. Schedule anything you want to keep first."
        ),
        input_schema={
            "type": "object",
            "properties": {"library_id": {"type": "string"}},
            "required": ["library_id"],
        },
    ),
    Tool(
        name="tp_create_library_item",
        description="Save a workout template to a library.",
        input_schema={
            "type": "object",
            "properties": {
                "library_id": {"type": "string"},
                "name": {"type": "string"},
                "sport_family_id": {
                    "type": "integer",
                    "description": "Sport ID (e.g. 2=Bike; see tp_get_workout_types)",
                },
                "sport_type_id": {
                    "type": "integer",
                    "description": "Sport subtype ID (e.g. 3=Road Bike)",
                },
                "duration_hours": {"type": "number"},
                "tss": {"type": "number"},
                "description": {"type": "string"},
                "structure": {"type": "object", "description": "Interval structure (nested object)"},
            },
            "required": ["library_id", "name", "sport_family_id", "sport_type_id"],
        },
    ),
    Tool(
        name="tp_update_library_item",
        description="Edit a workout template.",
        input_schema={
            "type": "object",
            "properties": {
                "library_id": {"type": "string"},
                "item_id": {"type": "string"},
                "name": {"type": "string"},
                "duration_hours": {"type": "number"},
                "tss": {"type": "number"},
                "description": {"type": "string"},
                "structure": {"type": "object"},
                "workout_type_id": {
                    "type": "integer",
                    "description": (
                        "Sport/workout type: 1=swim, 2=bike, 3=run, etc. "
                        "Sets the sport on templates saved without one."
                    ),
                },
                "workout_sub_type_id": {"type": "integer"},
            },
            "required": ["library_id", "item_id"],
        },
    ),
    Tool(
        name="tp_schedule_library_workout",
        description=(
            "Schedule a library template to a calendar date, for yourself or "
            "(coach accounts) for one or many athletes."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "library_id": {"type": "string"},
                "item_id": {"type": "string"},
                "date": {"type": "string", "description": "YYYY-MM-DD"},
                "athletes": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Bulk mode (coach accounts): athlete names or IDs to "
                        "schedule the same template to, one workout each. "
                        "Returns per-athlete results. Mutually exclusive with "
                        "'athlete'."
                    ),
                },
            },
            "required": ["library_id", "item_id", "date"],
        },
    ),
    Tool(
        name="tp_list_athletes",
        description="List athletes available to this account (coach accounts).",
        input_schema={
            "type": "object",
            "properties": {},
        },
    ),
    # --- Structured strength / gym workouts ---
    Tool(
        name="tp_search_exercises",
        description=(
            "Search the built-in strength exercise library by name (offline). "
            "Returns library exercise IDs to use in tp_create_strength_workout, "
            "plus each exercise's native parameters and a demo video URL."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Exercise name substring (case-insensitive)."},
                "queries": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "FORK: several names in one call. Returns {results: {name: {count, exercises}}}. "
                        "Use instead of query when looking up a whole session's exercises."
                    ),
                },
                "ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "FORK: reverse lookup — library title/parameters for these exercise ids.",
                },
                "limit": {"type": "integer", "description": "Max results, 1-100 (default 20)."},
                "muscle_group": {
                    "type": "string",
                    "description": "Optional muscle-group filter, e.g. 'glute', 'hamstring', 'chest'.",
                },
            },
            "required": [],
        },
    ),
    Tool(
        name="tp_create_strength_workout",
        description=(
            "Create a structured strength/gym workout on the athlete's calendar. "
            "Blocks of exercises (from tp_search_exercises) with sets and "
            "parameters (Reps, WeightKg, Duration, …)."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "Planned date YYYY-MM-DD."},
                "title": {"type": "string", "description": "Workout title, e.g. 'Upper Body'."},
                "instructions": {"type": "string", "description": "Optional session instructions."},
                "blocks": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": (
                        "Ordered blocks. Each block: {type: WarmUp|SingleExercise|"
                        "Superset|Circuit|CoolDown, title?, notes?, exercises: "
                        "[{id: '<library id>', notes?, sets: [{<param>: <value>}, ...]}]}. "
                        "Parameters: Reps, RepsPerSide, WeightKg, WeightLb, "
                        "WeightPerSideKg, WeightPerSideLb, WeightPercentage, Duration "
                        "(seconds), DistanceMeters/Km/Ft/Yd/Miles, HeightCm/M/In/Ft, "
                        "RPE, Watts, VelocityMetersPerSec, Cals. Superset/Circuit blocks "
                        "require the same number of sets for every exercise."
                    ),
                },
                "mobility": {"type": "boolean",
                             "description": "FORK: mobility-only session — skip the WarmUp-first check."},
                "force": {"type": "boolean",
                          "description": "FORK: write even if coaching checks fail (echoed as forced_past)."},
                "dry_run": {"type": "boolean",
                            "description": "FORK: run checks and resolve exercise names; create nothing."},
            },
            "required": ["date", "title", "blocks"],
        },
    ),
    Tool(
        name="tp_get_strength_summary",
        description="Get a strength workout's compliance summary (blocks/prescriptions/sets completed).",
        input_schema={
            "type": "object",
            "properties": {"workout_id": {"type": "string", "description": "Strength workout ID."}},
            "required": ["workout_id"],
        },
    ),
    Tool(
        name="tp_get_strength_workouts",
        description=(
            "List structured strength/gym workouts in a date range. Strength "
            "workouts live on a separate API and do NOT appear in tp_get_workouts; "
            "use this to find them and their IDs, then tp_get_strength_workout for "
            "full detail. Returns date, title, duration, compliance, set totals, "
            "and an exercise preview."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "start_date": {"type": "string", "description": "Range start YYYY-MM-DD."},
                "end_date": {"type": "string", "description": "Range end YYYY-MM-DD (inclusive)."},
            },
            "required": ["start_date", "end_date"],
        },
    ),
    Tool(
        name="tp_get_strength_library_templates",
        description=(
            "List the strength-builder templates saved in a workout library. "
            "These ActivityWorkoutTemplate items do NOT appear in "
            "tp_get_library_items (the exerciselibrary listing misses them "
            "entirely); use this to enumerate them. Returns template_id, name, "
            "planned TSS and duration (either may be null), set totals, and an "
            "exercise preview. library_id from tp_get_libraries."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "library_id": {"type": "string", "description": "Library ID from tp_get_libraries."},
            },
            "required": ["library_id"],
        },
    ),
    Tool(
        name="tp_get_strength_library_template",
        description=(
            "Get one strength-builder library template's full detail by its "
            "template_id (from tp_get_strength_library_templates): planned "
            "TSS plus blocks, exercises, and sets with prescribed values, in "
            "the same shape as tp_get_strength_workout."
        ),
        input_schema={
            "type": "object",
            "properties": {"template_id": {"type": "string", "description": "Strength library template ID."}},
            "required": ["template_id"],
        },
    ),
    Tool(
        name="tp_get_strength_workout",
        description=(
            "Get a strength workout's full detail by ID: blocks, exercises, and "
            "sets with prescribed vs executed values (Reps, WeightKg, …), plus "
            "RPE, feel and compliance. Get IDs from tp_get_strength_workouts."
        ),
        input_schema={
            "type": "object",
            "properties": {"workout_id": {"type": "string", "description": "Strength workout ID."}},
            "required": ["workout_id"],
        },
    ),
    Tool(
        name="tp_update_strength_workout",
        description=(
            "Update an existing strength workout in place: replace or append blocks, "
            "retitle, or mark it complete. Preserves everything else, including "
            "Garmin-derived TSS and the attached FIT file — so this is the correct "
            "way to fill in a device-synced workout that arrived with no structure. "
            "Never delete-and-recreate for that: exercise detail is rebuildable, "
            "HR-derived training load is not."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "workout_id": {"type": "string", "description": "Strength workout ID."},
                "blocks": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": (
                        "Blocks in the same shape as tp_create_strength_workout. "
                        "Omit to leave the existing structure untouched."
                    ),
                },
                "title": {"type": "string", "description": "Optional new title."},
                "instructions": {"type": "string", "description": "Optional new instructions."},
                "mode": {
                    "type": "string",
                    "enum": ["replace", "append"],
                    "description": "replace (default) swaps the blocks; append adds after them.",
                },
                "mark_complete": {
                    "type": "boolean",
                    "description": (
                        "Mark every set complete and copy prescribed values into executed "
                        "ones, so the workout reports real volume. Use when logging a "
                        "session already performed."
                    ),
                },
                "dry_run": {
                    "type": "boolean",
                    "description": "Report what would change without writing.",
                },
            },
            "required": ["workout_id"],
        },
    ),
    Tool(
        name="tp_delete_strength_workout",
        description="Delete a strength workout by ID.",
        input_schema={
            "type": "object",
            "properties": {"workout_id": {"type": "string", "description": "Strength workout ID."}},
            "required": ["workout_id"],
        },
    ),
    Tool(
        name="tp_list_groups",
        description="List the coach's athlete groups (TP exposes these as tags). "
                    "Returns id, name, athlete_count, is_default.",
        input_schema={
            "type": "object",
            "properties": {},
        },
    ),
    Tool(
        name="tp_list_athletes_in_group",
        description="List the athletes in one athlete group, with names resolved "
                    "from the coach's roster. Use tp_list_groups to get group_id.",
        input_schema={
            "type": "object",
            "properties": {
                "group_id": {
                    "type": "string",
                    "description": "Group (tag) ID from tp_list_groups.",
                },
            },
            "required": ["group_id"],
        },
    ),
    Tool(
        name="tp_create_group",
        description="Create a new athlete group.",
        input_schema={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "The group name."},
            },
            "required": ["name"],
        },
    ),
    Tool(
        name="tp_rename_group",
        description="Rename an athlete group. The default group cannot be renamed.",
        input_schema={
            "type": "object",
            "properties": {
                "group_id": {"type": "string", "description": "Group (tag) ID."},
                "name": {"type": "string", "description": "The new group name."},
            },
            "required": ["group_id", "name"],
        },
    ),
    Tool(
        name="tp_delete_group",
        description="Delete an athlete group (the grouping only — athletes are not "
                    "deleted). The default group cannot be deleted.",
        input_schema={
            "type": "object",
            "properties": {
                "group_id": {"type": "string", "description": "Group (tag) ID."},
            },
            "required": ["group_id"],
        },
    ),
    Tool(
        name="tp_add_athletes_to_group",
        description="Add one or more athletes to a group. Moving an athlete = add "
                    "to the new group + remove from the old one.",
        input_schema={
            "type": "object",
            "properties": {
                "group_id": {"type": "string", "description": "Group (tag) ID."},
                "athlete_ids": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "Athlete IDs to add.",
                },
            },
            "required": ["group_id", "athlete_ids"],
        },
    ),
    Tool(
        name="tp_remove_athletes_from_group",
        description="Remove one or more athletes from a group.",
        input_schema={
            "type": "object",
            "properties": {
                "group_id": {"type": "string", "description": "Group (tag) ID."},
                "athlete_ids": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "Athlete IDs to remove.",
                },
            },
            "required": ["group_id", "athlete_ids"],
        },
    ),
]

# ---------------------------------------------------------------------------
# Coach account support: inject 'athlete' parameter into all applicable tools
# ---------------------------------------------------------------------------
_ATHLETE_EXEMPT_TOOLS = {
    "tp_auth_status", "tp_refresh_auth", "tp_validate_structure",
    "tp_list_athletes", "tp_get_workout_types",
    # Coach-scoped — enumerates methods under the caller's own user, not an athlete.
    "tp_get_zone_methods",
    # Offline exercise-library search — not athlete-scoped.
    "tp_search_exercises",
    # Coach-scoped (groups belong to the coach, not a targeted athlete).
    "tp_list_groups", "tp_list_athletes_in_group",
    "tp_create_group", "tp_rename_group", "tp_delete_group",
    "tp_add_athletes_to_group", "tp_remove_athletes_from_group",
}

_ATHLETE_PARAM = {
    "type": "string",
    "description": "Target athlete name or ID (coach accounts only). Omit to use your own profile.",
}

# FORK (羅教練): lo_* tools live in tools/lo_tools.py and tools/lo_strength.py.
# Registered here, before the athlete-param injection and the metadata loop,
# so both treat them like every other tool; handlers are merged into
# _TOOL_HANDLERS right after it is created.
from tp_mcp.tools.lo_baseline import register_lo_baseline  # noqa: E402
from tp_mcp.tools.lo_hide import register_lo_hide  # noqa: E402
from tp_mcp.tools.lo_signals import register_lo_signals  # noqa: E402
from tp_mcp.tools.lo_capability import register_lo_capability  # noqa: E402
from tp_mcp.tools.lo_review import register_lo_review  # noqa: E402
from tp_mcp.tools.lo_sth import LO_STH_TOOLS, register_lo_sth  # noqa: E402
from tp_mcp.tools.lo_sth_ext import LO_STH_EXT_TOOLS, register_lo_sth_ext  # noqa: E402
from tp_mcp.tools.lo_sth_more import LO_STH_MORE_TOOLS, register_lo_sth_more  # noqa: E402
from tp_mcp.tools.lo_settings import register_lo_settings  # noqa: E402
from tp_mcp.tools.lo_run_tss import register_lo_run_tss  # noqa: E402
from tp_mcp.tools.lo_strength import register_lo_strength  # noqa: E402
from tp_mcp.tools.lo_sync import register_lo_sync  # noqa: E402
from tp_mcp.tools.lo_threshold import register_lo_threshold  # noqa: E402
from tp_mcp.tools.lo_tools import normalize_aliases, peek_payload_athlete, register_lo_tools  # noqa: E402
from tp_mcp.tools.lo_verify import register_lo_verify  # noqa: E402
from tp_mcp.tools.lo_verify_batch import register_lo_verify_batch  # noqa: E402
from tp_mcp.tools.lo_version import register_lo_version, stale_notice  # noqa: E402
from tp_mcp.tools.lo_weather import register_lo_weather  # noqa: E402
from tp_mcp.tools.lo_forecast import register_lo_forecast  # noqa: E402
from tp_mcp.tools.lo_race import register_lo_race  # noqa: E402
from tp_mcp.tools.lo_weekly import register_lo_weekly  # noqa: E402
from tp_mcp.tools.lo_plan_strength import register_lo_plan_strength  # noqa: E402
from tp_mcp.tools.lo_plans import register_lo_plans  # noqa: E402

_LO_HANDLERS: dict[str, Any] = {}


def _write_tool_error(name: str) -> str | None:
    """Append the current traceback to _scratch/logs/tool_errors.log (capped at ~1 MB)."""
    import datetime as _dt
    import re as _re
    import traceback as _tb
    from pathlib import Path as _Path
    try:
        scratch = _Path.home() / "trainingpeaks-mcp" / "_scratch"
        if not scratch.is_dir():
            return None
        path = scratch / "logs" / "tool_errors.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        old = path.read_text(encoding="utf-8") if path.exists() else ""
        if len(old) > 1_000_000:
            old = old[-500_000:]
        stamp = _dt.datetime.now().isoformat(timespec="seconds")
        # token-shaped runs (40+ url-safe chars) never go to a file a session can read
        body = _re.sub(r"[A-Za-z0-9_\-\.=%]{40,}", "<redacted>", _tb.format_exc())
        path.write_text(old + f"\n=== {stamp} {name}\n{body}", encoding="utf-8")
        return str(path)
    except OSError:
        return None
register_lo_tools(TOOLS, _LO_HANDLERS)
register_lo_strength(TOOLS, _LO_HANDLERS)
register_lo_review(TOOLS, _LO_HANDLERS)
register_lo_weekly(TOOLS, _LO_HANDLERS)  # FORK 2026-10-03: 週檢一次抓完
register_lo_verify(TOOLS, _LO_HANDLERS)
register_lo_sync(TOOLS, _LO_HANDLERS)
register_lo_sth(TOOLS, _LO_HANDLERS)  # FORK 2026-09-27: StrongTri proxy
register_lo_sth_ext(TOOLS, _LO_HANDLERS)  # FORK 2026-10-02: STH 提速 A/B/D
register_lo_sth_more(TOOLS, _LO_HANDLERS)  # FORK 2026-11-16: STH 優化七項（validate 轉接／閾值／待辦）
register_lo_settings(TOOLS, _LO_HANDLERS)  # FORK 2026-11-16: 設定健檢＋池長寫入
register_lo_run_tss(TOOLS, _LO_HANDLERS)  # FORK 2026-11-30: 跑步 TSS 功率→配速（rTSS）
register_lo_version(TOOLS, _LO_HANDLERS)  # FORK 2026-10-03: 重啟偵測
register_lo_threshold(TOOLS, _LO_HANDLERS)  # FORK 2026-10-03: 閾值驗證寫入（TECH-22/24）
register_lo_capability(TOOLS, _LO_HANDLERS)  # FORK 2026-10-03: 能力層 PROC-84/85
register_lo_weather(TOOLS, _LO_HANDLERS)  # FORK 2026-10-17: 歷史天氣 PROC-93
register_lo_forecast(TOOLS, _LO_HANDLERS)  # FORK 2026-10-21: 預報 PROC-85b
register_lo_race(TOOLS, _LO_HANDLERS)  # FORK 2026-11-02: 鐵人複盤 PROC-41g
register_lo_plans(TOOLS, _LO_HANDLERS)  # FORK 2026-11-12: 訓練計劃建立／寫課／改課
register_lo_plan_strength(TOOLS, _LO_HANDLERS)  # FORK 2026-11-18: 計劃裡的 Strength Builder 課
register_lo_baseline(TOOLS, _LO_HANDLERS)  # FORK 2026-11-17: 建課前置——教練改後的量級與課型常態
register_lo_hide(TOOLS, _LO_HANDLERS)  # FORK 2026-12-08: 排完整週後一次隱藏（教練在 TP 網頁公開）
register_lo_signals(TOOLS, _LO_HANDLERS)  # FORK 2026-12-08: 每日訊號帳本——選手在課上留了什麼
register_lo_verify_batch(TOOLS, _LO_HANDLERS)  # FORK 2026-11-22: 批次逐段驗收（閾值疑低估掃描）
_ATHLETE_EXEMPT_TOOLS |= set(LO_STH_TOOLS) | set(LO_STH_EXT_TOOLS) | set(LO_STH_MORE_TOOLS)  # STH 用 tri_user_id，不吃 TP athlete
_ATHLETE_EXEMPT_TOOLS.add("lo_weekly_check")  # takes its own `athletes` list
_ATHLETE_EXEMPT_TOOLS.add("lo_daily_signals")  # FORK 2026-12-08: takes its own `athletes` list
_ATHLETE_EXEMPT_TOOLS.add("lo_version")  # local, not athlete-scoped
_ATHLETE_EXEMPT_TOOLS.add("lo_capability_scan")  # takes its own `athletes` list
_ATHLETE_EXEMPT_TOOLS.add("lo_settings_audit")  # FORK 2026-11-16: takes its own `athletes` list
_ATHLETE_EXEMPT_TOOLS.add("lo_verify_intervals_batch")  # FORK 2026-11-22: every item carries its own athlete
_ATHLETE_EXEMPT_TOOLS.add("lo_diff_weeks_batch")  # FORK 2026-12-18: takes its own `athletes` list
# FORK 2026-11-12: training plans belong to the coach, not to a targeted athlete.
_ATHLETE_EXEMPT_TOOLS |= {
    "tp_list_training_plans", "tp_get_training_plan", "tp_get_training_plan_workouts",
    "lo_plan_get_workouts", "lo_plan_create", "lo_plan_update_meta", "lo_plan_add_workouts",
    "lo_plan_update_workout", "lo_plan_delete_workouts", "lo_plan_replace_workouts",
    "lo_plan_get_strength_workouts", "lo_plan_add_strength_workouts",  # FORK 2026-11-18
}

for _tool in TOOLS:
    if _tool.name not in _ATHLETE_EXEMPT_TOOLS:
        _tool.input_schema["properties"]["athlete"] = _ATHLETE_PARAM

# --- LOCAL PATCH (羅教練 2026/08/19): save_to ------------------------------
# 目的：大量抓數的排程任務（weekly-athlete-monday）不必把完整 JSON 讀進
# context 再重新輸出成檔——帶 save_to 時工具端直接落地，只回傳小摘要。
# git pull 後若本段消失，用專案資料夾 tp-ai-layer/tools/tp-mcp-save-to.patch
# 重套（git apply）。
_SAVE_TO_TOOLS = {
    "tp_get_workouts", "tp_get_fitness", "tp_get_metrics",
    # FORK 2026-09-17: the dump mode always worked for any tool (it is applied at
    # dispatch); listing it in the schema is what makes it discoverable.
    "tp_get_workout", "tp_get_strength_workout", "tp_get_strength_workouts",
    "tp_get_events", "tp_get_weekly_summary", "tp_get_workout_comments", "tp_get_atp",
}

_SAVE_TO_PARAM = {
    "type": "string",
    "description": (
        "Optional absolute file path ON THE MACHINE RUNNING THIS SERVER (the "
        "coach's Mac) — not the caller's filesystem, which is a common source "
        "of 'file not found' when a helper script then tries to read it back. "
        "If set, the full JSON response is written to this file and only a "
        "compact summary is returned (saves context for bulk fetches)."
    ),
}

for _tool in TOOLS:
    if _tool.name in _SAVE_TO_TOOLS:
        _tool.input_schema["properties"]["save_to"] = _SAVE_TO_PARAM


def _dump_and_summarize(name: str, result: Any, save_to: str) -> dict[str, Any]:
    """Write full result JSON to save_to; return a compact summary."""
    from pathlib import Path

    p = Path(os.path.expanduser(save_to))
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    summary: dict[str, Any] = {"saved_to": str(p), "tool": name}
    if not isinstance(result, dict):
        return summary
    if name == "tp_get_workouts":
        ws = result.get("workouts", [])
        per: dict[str, int] = {}
        for w in ws:
            k = f"{w.get('sport', '?')}/{w.get('type', '?')}"
            per[k] = per.get(k, 0) + 1
        sample = next((w for w in ws if w.get("type") == "completed"),
                      ws[0] if ws else None)
        summary.update({
            "count": result.get("count", len(ws)),
            "date_range": result.get("date_range"),
            "per_sport_type": per,
            # 身分核對用：首堂已完成課的處方區間（對照深檔 FTP／閾值）
            "identity_sample": None if sample is None else {
                "date": sample.get("date"), "sport": sample.get("sport"),
                "title": sample.get("title"),
                "description_head": (sample.get("description") or "")[:160],
            },
        })
    elif name == "tp_get_fitness":
        summary.update({
            "start_date": result.get("start_date"),
            "end_date": result.get("end_date"),
            "current": result.get("current"),
            "daily_count": len(result.get("daily_data", [])),
        })
    elif name == "tp_get_workout":
        # FORK (2026/10/03): the generic 10-key cut hid metrics/structured_workout and
        # read as "tp_get_workout has no structure". Say what is actually in the file.
        sw = result.get("structured_workout")
        summary.update({
            "id": result.get("id"), "date": result.get("date"), "title": result.get("title"),
            "sport": result.get("sport"),
            "has_structured_workout": bool(isinstance(sw, dict) and sw.get("structure")),
            "structure_blocks": len(sw.get("structure") or []) if isinstance(sw, dict) else 0,
            "metrics": {k: v for k, v in (result.get("metrics") or {}).items()
                        if k in ("duration_planned", "tss_planned", "distance_planned_km",
                                 "duration_actual", "tss_actual", "distance_actual_km") and v is not None},
            "top_level_keys": list(result),
        })
    else:
        summary["top_level_keys"] = list(result)
    return summary
# --- END LOCAL PATCH -------------------------------------------------------


# ---------------------------------------------------------------------------
# Tool metadata: display titles + behaviour annotations
#
# Derived from tool names plus the explicit exception sets below, so a new tool
# gets correct metadata automatically when its name follows the conventions
# (tp_get_*/tp_list_* read, tp_delete_* destroy, tp_create_* create, ...) and
# only needs listing here when it does not. tests/test_tool_metadata.py guards
# every tool.
# ---------------------------------------------------------------------------

_READ_ONLY_PREFIXES = ("tp_get_", "tp_list_", "tp_download_", "tp_search_", "tp_validate_", "tp_analyze_")
_READ_ONLY_EXTRA = {  # FORK: lo_ read tools
    "tp_auth_status", "lo_get_week_for_validate", "lo_diff_week", "lo_weekly_check", "lo_load_baseline",
    "lo_version", "lo_capability_scan", "lo_weather_history", "lo_weather_forecast",
    "lo_plan_get_workouts", "lo_plan_get_strength_workouts", "lo_verify_intervals_batch",
    "lo_daily_signals", "lo_diff_weeks_batch",
}

# Irrecoverable data removal. Everything else that writes is recoverable by a
# follow-up call (update/re-add), so destructiveHint stays False there.
_DESTRUCTIVE_TOOLS = {
    "tp_delete_availability",
    "tp_delete_equipment",
    "tp_delete_event",
    "tp_delete_group",
    "tp_delete_library",
    "tp_delete_note",
    "tp_delete_strength_workout",
    "tp_delete_workout",
    "tp_delete_workout_file",
    "tp_remove_athletes_from_group",
    "lo_plan_delete_workouts",  # FORK 2026-11-12
    "lo_plan_replace_workouts",  # FORK 2026-11-16: deletes the old set after the new one lands
}

# Writes that append or create: repeating the call duplicates data. Updates,
# sets, deletes and membership changes converge on the same state and are
# therefore idempotent.
_NON_IDEMPOTENT_WRITES = {
    "tp_add_note_comment",
    "tp_add_workout_comment",
    "tp_apply_training_plan",
    "tp_copy_workout",
    "tp_create_availability",
    "tp_create_equipment",
    "tp_create_event",
    "tp_create_group",
    "tp_create_library",
    "tp_create_library_item",
    "tp_create_note",
    "tp_create_strength_workout",
    "tp_create_workout",
    # LOCAL PATCH (羅教練 2026/08/21): idempotent only while skip_if_exists is
    # left on (its default), so it is classed with the appending writes.
    "tp_create_workouts_batch",
    "tp_create_zones",
    "tp_log_metrics",
    "tp_schedule_library_workout",
    "tp_upload_workout_file",
    "lo_sth_create_week",  # FORK: creates STH sessions (duplicates if repeated)
    # FORK 2026-11-12: lo_plan_create refuses a duplicate title and lo_plan_add_workouts
    # skips same day + sport + title by default, but both append when told not to.
    "lo_plan_create", "lo_plan_add_workouts", "lo_plan_replace_workouts",
    "lo_plan_add_strength_workouts",  # FORK 2026-11-18: same day + title is skipped by default
}

_TITLE_ACRONYMS = {"atp": "ATP", "ftp": "FTP", "hr": "HR", "prs": "PRs"}
_TITLE_OVERRIDES = {
    "tp_auth_status": "Check auth status",
    "tp_get_atp": "Get ATP (annual training plan)",
}


def _derive_title(name: str) -> str:
    words = name.removeprefix("tp_").removeprefix("lo_").split("_")
    words = [_TITLE_ACRONYMS.get(w, w) for w in words]
    return (words[0].capitalize() + " " + " ".join(words[1:])).strip()


for _tool in TOOLS:
    _read_only = _tool.name.startswith(_READ_ONLY_PREFIXES) or _tool.name in _READ_ONLY_EXTRA
    _tool.title = _TITLE_OVERRIDES.get(_tool.name, _derive_title(_tool.name))
    _tool.annotations = ToolAnnotations(
        read_only_hint=_read_only,
        destructive_hint=_tool.name in _DESTRUCTIVE_TOOLS,
        idempotent_hint=_tool.name not in _NON_IDEMPOTENT_WRITES,
        open_world_hint=True,  # every tool talks to the external TrainingPeaks API
    )


# ---------------------------------------------------------------------------
# FORK 2026-10-03: toolsets. 107 tools ≈ 108k characters of schema; about a third
# belong to features this coaching practice never uses (equipment, groups, plan
# store, library authoring, nutrition, file upload/pairing), and tp_update_workout
# is the unverified path TECH-40 forbids. The default "coach" toolset hides them
# from tools/list and refuses them at dispatch with a pointer; TP_MCP_TOOLSET=full
# restores the upstream surface.
# ---------------------------------------------------------------------------
_HIDE_EQUIPMENT = ("tp_get_equipment", "tp_create_equipment", "tp_update_equipment", "tp_delete_equipment")
_HIDE_GROUPS = ("tp_list_groups", "tp_list_athletes_in_group", "tp_create_group", "tp_rename_group",
                "tp_delete_group", "tp_add_athletes_to_group", "tp_remove_athletes_from_group")
# FORK 2026-11-07: tp_get_libraries stays visible (read-only) — PR #196's strength-template
# tools need a library_id, and the strength templates are not in 3818233.
_HIDE_LIBRARY = ("tp_get_library_items", "tp_get_library_item", "tp_create_library",
                 "tp_delete_library", "tp_create_library_item", "tp_update_library_item",
                 "tp_schedule_library_workout")
# FORK 2026-11-12: list / summary are visible again (plan authoring, lo_plans.py).
# tp_get_training_plan_workouts is replaced by lo_plan_get_workouts (ids + week/day);
# apply stays hidden. Both are listed in _COACH_HIDDEN below.
_HIDE_FILES = ("tp_upload_workout_file", "tp_download_workout_file", "tp_delete_workout_file",
               "tp_pair_workout", "tp_unpair_workout")
_COACH_HIDDEN: dict[str, str] = {
    **dict.fromkeys(_HIDE_EQUIPMENT, "equipment is not used in this practice"),
    **dict.fromkeys(_HIDE_GROUPS, "athlete groups are managed in the TP web UI"),
    **dict.fromkeys(_HIDE_LIBRARY, "the TP library (3818233) is for the coach's manual scheduling; "
                                   "the model builds with tp_create_workouts_batch (sop-weekly Step 4)"),
    "tp_get_training_plan_workouts": "use lo_plan_get_workouts (returns workout ids and week/day)",
    "tp_apply_training_plan": "applying a plan to an athlete is not used here (the native apply has "
                              "a destructive history); athletes get individually built weeks",
    **dict.fromkeys(("tp_get_nutrition", "tp_update_nutrition"), "nutrition is not tracked here"),
    **dict.fromkeys(_HIDE_FILES, "file upload/pairing is done by the athlete's devices"),
    "tp_create_zones": "use lo_update_threshold_verified(create_if_missing=true) — creates the set, then verifies",
    "tp_update_workout": "use lo_update_workout_verified (TECH-40: tp_update_workout can return "
                         "success without landing)",
    # FORK 2026-11-06 (coach menu): CLAUDE.md forbids workout comments; threshold writes
    # must go through the verified wrapper (TECH-22/24). lo_threshold imports the
    # settings functions directly, so hiding them here does not affect it.
    "tp_add_workout_comment": "forbidden by the coach (CLAUDE.md): explanations go in the "
                              "workout description via lo_update_workout_verified",
    **dict.fromkeys(("tp_update_ftp", "tp_update_hr_zones", "tp_update_speed_zones"),
                    "use lo_update_threshold_verified (TECH-22/24: snapshot, write, read back, "
                    "collateral-change check)"),
    # FORK 2026-11-16: athlete-visible text outside the description is the same channel the
    # coach forbade for comments; zone creation now goes through lo_update_threshold_verified.
    **dict.fromkeys(("tp_add_note_comment", "tp_set_workout_note"),
                    "athlete-visible notes/comments are not written by the model (CLAUDE.md); "
                    "put text in the workout description via lo_update_workout_verified"),
}


def _toolset() -> str:
    return os.environ.get("TP_MCP_TOOLSET", "coach").strip().lower() or "coach"


def _hidden(name: str) -> str | None:
    return _COACH_HIDDEN.get(name) if _toolset() != "full" else None


async def list_tools() -> list[Tool]:
    """List available tools (plain function - tests call it directly)."""
    if _toolset() == "full":
        return TOOLS
    return [t for t in TOOLS if t.name not in _COACH_HIDDEN]


# ---------------------------------------------------------------------------
# Tool dispatch
# ---------------------------------------------------------------------------

# Map tool names to handler functions for cleaner dispatch
_TOOL_HANDLERS: dict[str, Any] = {}
_TOOL_HANDLERS.update(_LO_HANDLERS)  # FORK


def _handler(name: str):
    """Decorator to register a tool handler."""
    def decorator(fn):
        _TOOL_HANDLERS[name] = fn
        return fn
    return decorator


# --- Auth & Profile ---
@_handler("tp_auth_status")
async def _h_auth_status(args): return await tp_auth_status()

@_handler("tp_get_profile")
async def _h_get_profile(args): return await tp_get_profile()

@_handler("tp_list_athletes")
async def _h_list_athletes(args): return await tp_list_athletes()

@_handler("tp_list_groups")
async def _h_list_groups(args): return await tp_list_groups()

@_handler("tp_list_athletes_in_group")
async def _h_list_athletes_in_group(args): return await tp_list_athletes_in_group(group_id=args["group_id"])

@_handler("tp_create_group")
async def _h_create_group(args): return await tp_create_group(name=args["name"])

@_handler("tp_rename_group")
async def _h_rename_group(args): return await tp_rename_group(group_id=args["group_id"], name=args["name"])

@_handler("tp_delete_group")
async def _h_delete_group(args): return await tp_delete_group(group_id=args["group_id"])

@_handler("tp_add_athletes_to_group")
async def _h_add_athletes_to_group(args):
    return await tp_add_athletes_to_group(
        group_id=args["group_id"], athlete_ids=args["athlete_ids"]
    )

@_handler("tp_remove_athletes_from_group")
async def _h_remove_athletes_from_group(args):
    return await tp_remove_athletes_from_group(
        group_id=args["group_id"], athlete_ids=args["athlete_ids"]
    )

@_handler("tp_refresh_auth")
async def _h_refresh_auth(args): return await tp_refresh_auth(browser=args.get("browser", "auto"))

# --- Workouts ---
@_handler("tp_get_workouts")
async def _h_get_workouts(args):
    return await tp_get_workouts(
        start_date=args["start_date"], end_date=args["end_date"],
        workout_filter=args.get("type", "all"),
    )

@_handler("tp_get_workout")
async def _h_get_workout(args): return await tp_get_workout(workout_id=args["workout_id"])

@_handler("tp_create_workout")
async def _h_create_workout(args):
    return await tp_create_workout(
        date_str=args["date"], sport=args["sport"], title=args["title"],
        duration_minutes=args.get("duration_minutes"),
        description=args.get("description"), distance_km=args.get("distance_km"),
        tss_planned=args.get("tss_planned"), structure=args.get("structure"),
        structured_workout=args.get("structured_workout"),
        subtype_id=args.get("subtype_id"), tags=args.get("tags"),
        feeling=args.get("feeling"), rpe=args.get("rpe"),
        is_hidden=args.get("is_hidden", False),
    )

# LOCAL PATCH (羅教練 2026/08/21): batch create
@_handler("tp_create_workouts_batch")
async def _h_create_workouts_batch(args):
    # FORK: payload_file — merge file values under explicit args
    if args.get("payload_file"):
        try:
            with open(args["payload_file"], encoding="utf-8") as fh:
                file_args = json.load(fh)
        except (OSError, ValueError) as e:
            return {"isError": True, "error_code": "INVALID_ARGS",
                    "message": f"payload_file unreadable: {e}"}
        if not isinstance(file_args, dict):
            return {"isError": True, "error_code": "INVALID_ARGS",
                    "message": "payload_file must contain a JSON object"}
        file_args.pop("athlete", None)  # athlete is dispatch-level (already applied)
        merged = {**file_args, **{k: v for k, v in args.items() if k != "payload_file"}}
        args = merged
    if "workouts" not in args:
        return {"isError": True, "error_code": "INVALID_ARGS",
                "message": "workouts (or payload_file containing workouts) is required"}
    return await tp_create_workouts_batch(
        workouts=args["workouts"],
        expect_athlete_name=args.get("expect_athlete_name"),
        dry_run=args.get("dry_run", False),
        on_error=args.get("on_error", "stop"),
        skip_if_exists=args.get("skip_if_exists", True),
        readback=args.get("readback", True),
        readback_save_to=args.get("readback_save_to"),
        readback_week_start=args.get("readback_week_start"),
        readback_week_end=args.get("readback_week_end"),
        target_tss=args.get("target_tss"),
    )

@_handler("tp_update_workout")
async def _h_update_workout(args):
    return await tp_update_workout(
        workout_id=args["workout_id"], sport=args.get("sport"),
        subtype_id=args.get("subtype_id"), title=args.get("title"),
        description=args.get("description"), date=args.get("date"),
        duration_minutes=args.get("duration_minutes"),
        distance_km=args.get("distance_km"), tss_planned=args.get("tss_planned"),
        tags=args.get("tags"), athlete_comment=args.get("athlete_comment"),
        coach_comment=args.get("coach_comment"), feeling=args.get("feeling"),
        rpe=args.get("rpe"), structure=args.get("structure"),
        structured_workout=args.get("structured_workout"),
        is_hidden=args.get("is_hidden"),
    )

@_handler("tp_delete_workout")
async def _h_delete_workout(args): return await tp_delete_workout(workout_id=args["workout_id"])

@_handler("tp_copy_workout")
async def _h_copy_workout(args):
    return await tp_copy_workout(
        workout_id=args["workout_id"], target_date=args["target_date"],
        title=args.get("title"),
    )

@_handler("tp_reorder_workouts")
async def _h_reorder(args): return await tp_reorder_workouts(workout_ids=args["workout_ids"])

@_handler("tp_unpair_workout")
async def _h_unpair(args): return await tp_unpair_workout(workout_id=args["workout_id"])

@_handler("tp_pair_workout")
async def _h_pair(args):
    return await tp_pair_workout(
        completed_workout_id=args["completed_workout_id"],
        planned_workout_id=args["planned_workout_id"],
    )

@_handler("tp_get_workout_comments")
async def _h_get_comments(args): return await tp_get_workout_comments(workout_id=args["workout_id"])

@_handler("tp_add_workout_comment")
async def _h_add_comment(args):
    return await tp_add_workout_comment(workout_id=args["workout_id"], comment=args["comment"])

@_handler("tp_get_workout_note")
async def _h_get_workout_note(args):
    return await tp_get_workout_note(workout_id=args["workout_id"])

@_handler("tp_set_workout_note")
async def _h_set_workout_note(args):
    return await tp_set_workout_note(workout_id=args["workout_id"], note=args["note"])

@_handler("tp_upload_workout_file")
async def _h_upload_workout_file(args):
    return await tp_upload_workout_file(
        workout_id=args["workout_id"],
        file_path=args.get("file_path"),
        file_data_base64=args.get("file_data_base64"),
        workout_day=args.get("workout_day"),
    )

@_handler("tp_download_workout_file")
async def _h_download_workout_file(args):
    return await tp_download_workout_file(
        workout_id=args["workout_id"],
        file_id=args["file_id"],
        output_path=args.get("output_path"),
    )

@_handler("tp_delete_workout_file")
async def _h_delete_workout_file(args):
    return await tp_delete_workout_file(
        workout_id=args["workout_id"],
        file_id=args["file_id"],
    )

@_handler("tp_validate_structure")
async def _h_validate_structure(args): return await tp_validate_structure(structure=args["structure"])

# --- Analysis & Peaks ---
@_handler("tp_get_workout_prs")
async def _h_get_prs(args): return await tp_get_workout_prs(workout_id=args["workout_id"])

@_handler("tp_get_peaks")
async def _h_get_peaks(args):
    return await tp_get_peaks(sport=args["sport"], pr_type=args["pr_type"], days=args.get("days", 3650))

@_handler("tp_analyze_workout")
async def _h_analyze(args):
    res = await tp_analyze_workout(workout_id=args["workout_id"], save_to=args.get("save_to"),
                                   detail=args.get("detail", "compact"), split_km=args.get("split_km"))
    # FORK PROC-93b (2026/10/20): every analysis carries the day's weather
    if args.get("weather", True) and isinstance(res, dict) and not res.get("isError"):
        from tp_mcp.tools.lo_weather import weather_brief
        res["weather"] = await weather_brief(str(args["workout_id"]), res,
                                             athlete=args.get("athlete") or athlete_override.get())
    return res

# --- Structured strength / gym ---
@_handler("tp_search_exercises")
async def _h_search_exercises(args):
    # FORK: reverse lookup by id
    if args.get("ids"):
        from tp_mcp.tools.strength import tp_lookup_exercise_ids
        return tp_lookup_exercise_ids(args["ids"])
    # FORK: batch mode
    if args.get("queries"):
        results = {}
        for q in args["queries"]:
            results[str(q)] = await tp_search_exercises(
                query=str(q), limit=args.get("limit", 5), muscle_group=args.get("muscle_group"))
        return {"batch": True, "results": results,
                "not_found": [q for q, r in results.items() if not (r.get("count") or 0)]}
    if not args.get("query") and not args.get("muscle_group"):
        return {"isError": True, "error_code": "INVALID_ARGS",
                "message": "Provide query, queries[] or muscle_group."}
    return await tp_search_exercises(
        query=args.get("query", ""), limit=args.get("limit", 20),
        muscle_group=args.get("muscle_group"))

@_handler("tp_create_strength_workout")
async def _h_create_strength(args):
    return await tp_create_strength_workout(
        date=args["date"], title=args["title"],
        blocks=args.get("blocks") or [], instructions=args.get("instructions"),
        mobility=bool(args.get("mobility")), force=bool(args.get("force")),
        dry_run=bool(args.get("dry_run")))

@_handler("tp_get_strength_summary")
async def _h_get_strength_summary(args):
    return await tp_get_strength_summary(workout_id=args["workout_id"])

@_handler("tp_get_strength_workouts")
async def _h_get_strength_workouts(args):
    return await tp_get_strength_workouts(
        start_date=args["start_date"], end_date=args["end_date"])

@_handler("tp_get_strength_library_templates")
async def _h_get_strength_library_templates(args):
    return await tp_get_strength_library_templates(library_id=args["library_id"])

@_handler("tp_get_strength_library_template")
async def _h_get_strength_library_template(args):
    return await tp_get_strength_library_template(template_id=args["template_id"])

@_handler("tp_get_strength_workout")
async def _h_get_strength_workout(args):
    return await tp_get_strength_workout(workout_id=args["workout_id"])

@_handler("tp_update_strength_workout")
async def _h_update_strength(args):
    return await tp_update_strength_workout(
        workout_id=args["workout_id"], blocks=args.get("blocks"),
        title=args.get("title"), instructions=args.get("instructions"),
        mode=args.get("mode", "replace"),
        mark_complete=bool(args.get("mark_complete", False)),
        dry_run=bool(args.get("dry_run", False)))

@_handler("tp_delete_strength_workout")
async def _h_delete_strength(args):
    return await tp_delete_strength_workout(workout_id=args["workout_id"])

# --- Fitness & Summary ---
@_handler("tp_get_fitness")
async def _h_get_fitness(args):
    return await tp_get_fitness(
        days=args.get("days", 90), start_date=args.get("start_date"),
        end_date=args.get("end_date"),
    )

@_handler("tp_get_weekly_summary")
async def _h_weekly_summary(args): return await tp_get_weekly_summary(week_of=args.get("week_of"))

@_handler("tp_get_atp")
async def _h_get_atp(args): return await tp_get_atp(start_date=args["start_date"], end_date=args["end_date"])

@_handler("tp_list_training_plans")
async def _h_list_training_plans(args): return await tp_list_training_plans()

@_handler("tp_get_training_plan")
async def _h_get_training_plan(args): return await tp_get_training_plan(plan_id=args["plan_id"])

@_handler("tp_get_training_plan_workouts")
async def _h_get_training_plan_workouts(args): return await tp_get_training_plan_workouts(plan_id=args["plan_id"])

@_handler("tp_apply_training_plan")
async def _h_apply_training_plan(args):
    return await tp_apply_training_plan(plan_id=args["plan_id"], start_date=args["start_date"])

# --- Athlete Settings ---
@_handler("tp_get_athlete_settings")
async def _h_get_settings(args): return await tp_get_athlete_settings(brief=bool(args.get("brief", False)))

@_handler("tp_update_ftp")
async def _h_update_ftp(args):
    return await tp_update_ftp(ftp=args["ftp"], workout_type=args.get("workout_type", "bike"))

@_handler("tp_update_hr_zones")
async def _h_update_hr(args):
    return await tp_update_hr_zones(
        threshold_hr=args.get("threshold_hr"), max_hr=args.get("max_hr"),
        resting_hr=args.get("resting_hr"), workout_type=args.get("workout_type", "general"),
    )

@_handler("tp_update_speed_zones")
async def _h_update_speed(args):
    return await tp_update_speed_zones(
        run_threshold_pace=args.get("run_threshold_pace"),
        swim_threshold_pace=args.get("swim_threshold_pace"),
    )

@_handler("tp_create_zones")
async def _h_create_zones(args):
    return await tp_create_zones(
        metric=args["metric"], workout_type=args["workout_type"],
        calculation_method=args["calculation_method"],
        threshold=args.get("threshold"), pace=args.get("pace"),
        max_hr=args.get("max_hr"), resting_hr=args.get("resting_hr"),
        distance=args.get("distance", 0),
    )

@_handler("tp_update_nutrition")
async def _h_update_nutrition(args): return await tp_update_nutrition(planned_calories=args["planned_calories"])

@_handler("tp_get_pool_length_settings")
async def _h_pool(args): return await tp_get_pool_length_settings()

# --- Health Metrics ---
@_handler("tp_log_metrics")
async def _h_log_metrics(args):
    return await tp_log_metrics(
        date=args["date"], weight_kg=args.get("weight_kg"), pulse=args.get("pulse"),
        hrv=args.get("hrv"), sleep_hours=args.get("sleep_hours"), spo2=args.get("spo2"),
        steps=args.get("steps"), rmr=args.get("rmr"), injury=args.get("injury"),
    )

@_handler("tp_get_metrics")
async def _h_get_metrics(args):
    return await tp_get_metrics(start_date=args["start_date"], end_date=args["end_date"],
                                detail=args.get("detail", "compact"))

@_handler("tp_get_nutrition")
async def _h_get_nutrition(args):
    return await tp_get_nutrition(start_date=args["start_date"], end_date=args["end_date"])

# --- Equipment ---
@_handler("tp_get_equipment")
async def _h_get_equipment(args): return await tp_get_equipment(type=args.get("type", "all"))

@_handler("tp_create_equipment")
async def _h_create_equipment(args):
    return await tp_create_equipment(
        name=args["name"], type=args["type"], brand=args.get("brand"),
        model=args.get("model"), notes=args.get("notes"),
        date_of_purchase=args.get("date_of_purchase"),
        starting_distance_km=args.get("starting_distance_km"),
        max_distance_km=args.get("max_distance_km"),
        is_default=args.get("is_default", False),
        wheels=args.get("wheels"), crank_length_mm=args.get("crank_length_mm"),
    )

@_handler("tp_update_equipment")
async def _h_update_equipment(args):
    return await tp_update_equipment(
        equipment_id=args["equipment_id"], name=args.get("name"),
        brand=args.get("brand"), model=args.get("model"), notes=args.get("notes"),
        retired=args.get("retired"), is_default=args.get("is_default"),
        max_distance_km=args.get("max_distance_km"),
        wheels=args.get("wheels"), crank_length_mm=args.get("crank_length_mm"),
    )

@_handler("tp_delete_equipment")
async def _h_delete_equipment(args): return await tp_delete_equipment(equipment_id=args["equipment_id"])

# --- Events & Calendar ---
@_handler("tp_get_focus_event")
async def _h_focus_event(args): return await tp_get_focus_event()

@_handler("tp_get_next_event")
async def _h_next_event(args): return await tp_get_next_event()

@_handler("tp_get_events")
async def _h_get_events(args):
    return await tp_get_events(start_date=args["start_date"], end_date=args["end_date"])

@_handler("tp_create_event")
async def _h_create_event(args):
    return await tp_create_event(
        name=args["name"], date=args["date"], event_type=args.get("event_type"),
        priority=args.get("priority"), distance_km=args.get("distance_km"),
        ctl_target=args.get("ctl_target"), description=args.get("description"),
    )

@_handler("tp_update_event")
async def _h_update_event(args):
    return await tp_update_event(
        event_id=args["event_id"], name=args.get("name"), date=args.get("date"),
        event_type=args.get("event_type"), priority=args.get("priority"),
        distance_km=args.get("distance_km"), ctl_target=args.get("ctl_target"),
        description=args.get("description"), workout_ids=args.get("workout_ids"),
    )

@_handler("tp_delete_event")
async def _h_delete_event(args): return await tp_delete_event(event_id=args["event_id"])

@_handler("tp_create_note")
async def _h_create_note(args):
    return await tp_create_note(
        date=args["date"], title=args["title"], description=args.get("description"),
    )

@_handler("tp_delete_note")
async def _h_delete_note(args): return await tp_delete_note(note_id=args["note_id"])

@_handler("tp_get_note")
async def _h_get_note(args): return await tp_get_note(note_id=args["note_id"])

@_handler("tp_update_note")
async def _h_update_note(args):
    return await tp_update_note(
        note_id=args["note_id"],
        title=args.get("title"),
        description=args.get("description"),
        date=args.get("date"),
        is_hidden=args.get("is_hidden"),
    )

@_handler("tp_get_note_comments")
async def _h_get_note_comments(args): return await tp_get_note_comments(note_id=args["note_id"])

@_handler("tp_add_note_comment")
async def _h_add_note_comment(args):
    return await tp_add_note_comment(note_id=args["note_id"], comment=args["comment"])

@_handler("tp_list_notes")
async def _h_list_notes(args):
    return await tp_list_notes(start_date=args["start_date"], end_date=args["end_date"])

@_handler("tp_get_availability")
async def _h_get_avail(args):
    return await tp_get_availability(start_date=args["start_date"], end_date=args["end_date"])

@_handler("tp_create_availability")
async def _h_create_avail(args):
    return await tp_create_availability(
        start_date=args["start_date"], end_date=args["end_date"],
        limited=args.get("limited", False), sport_types=args.get("sport_types"),
        description=args.get("description"),
    )

@_handler("tp_delete_availability")
async def _h_delete_avail(args): return await tp_delete_availability(availability_id=args["availability_id"])

# --- Workout Types ---
@_handler("tp_get_workout_types")
async def _h_workout_types(args): return await tp_get_workout_types()

@_handler("tp_get_zone_methods")
async def _h_zone_methods(args): return await tp_get_zone_methods(metric=args.get("metric"))

# --- Workout Library ---
@_handler("tp_get_libraries")
async def _h_get_libs(args): return await tp_get_libraries()

@_handler("tp_get_library_items")
async def _h_get_lib_items(args): return await tp_get_library_items(library_id=args["library_id"])

@_handler("tp_get_library_item")
async def _h_get_lib_item(args):
    return await tp_get_library_item(library_id=args["library_id"], item_id=args["item_id"])

@_handler("tp_create_library")
async def _h_create_lib(args): return await tp_create_library(name=args["name"])

@_handler("tp_delete_library")
async def _h_delete_lib(args): return await tp_delete_library(library_id=args["library_id"])

@_handler("tp_create_library_item")
async def _h_create_lib_item(args):
    return await tp_create_library_item(
        library_id=args["library_id"], name=args["name"],
        sport_family_id=args["sport_family_id"], sport_type_id=args["sport_type_id"],
        duration_hours=args.get("duration_hours"), tss=args.get("tss"),
        description=args.get("description"), structure=args.get("structure"),
    )

@_handler("tp_update_library_item")
async def _h_update_lib_item(args):
    return await tp_update_library_item(
        library_id=args["library_id"], item_id=args["item_id"],
        name=args.get("name"), duration_hours=args.get("duration_hours"),
        tss=args.get("tss"), description=args.get("description"),
        structure=args.get("structure"),
        workout_type_id=args.get("workout_type_id"),
        workout_sub_type_id=args.get("workout_sub_type_id"),
    )

@_handler("tp_schedule_library_workout")
async def _h_schedule_lib(args):
    return await tp_schedule_library_workout(
        library_id=args["library_id"], item_id=args["item_id"], date=args["date"],
        athletes=args.get("athletes"),
    )


_TOOLS_BY_NAME = {_tool.name: _tool for _tool in TOOLS}


async def call_tool(name: str, arguments: dict[str, Any] | None = None) -> list[TextContent]:
    """Handle tool calls (plain function - tests call it directly).

    SDK v2 applies no argument validation of its own (v1's decorator validated
    against inputSchema), so required keys are checked here to keep missing-arg
    errors readable for the model instead of surfacing as internal errors.
    """
    logger.info("Tool call: %s", name)

    # A client may legally omit arguments entirely for no-arg tools.
    args = dict(arguments or {})
    # Extract athlete targeting for coach accounts and set context var
    # FORK: a payload_file may carry "athlete"; it must be honoured here, before
    # the contextvar is set, or the whole batch resolves to the coach's own
    # account (bug report 2026-09-16: ATHLETE_MISMATCH 'Coach Lo').
    if "athlete" not in args and args.get("payload_file"):
        _file_athlete = peek_payload_athlete(args["payload_file"])
        if _file_athlete:
            args["athlete"] = _file_athlete
    athlete_target = args.pop("athlete", None)
    # LOCAL PATCH: save_to — dump-to-file mode (see _dump_and_summarize)
    # FORK 2026-09-16: a tool that declares its own `save_to` (lo_get_week_for_validate)
    # keeps it; popping it here made that tool fail its own required-arg check.
    _own_save_to = (
        name not in _SAVE_TO_TOOLS
        and "save_to" in (_TOOLS_BY_NAME.get(name).input_schema.get("properties", {})
                          if _TOOLS_BY_NAME.get(name) else {})
    )
    save_to = None if _own_save_to else args.pop("save_to", None)
    token = athlete_override.set(athlete_target)
    try:
        handler = _TOOL_HANDLERS.get(name)
        tool = _TOOLS_BY_NAME.get(name)
        _why_hidden = _hidden(name)
        if _why_hidden:
            result = {
                "isError": True,
                "error_code": "HIDDEN_TOOL",
                "message": (f"{name} is hidden in the coach toolset: {_why_hidden}. "
                            "Set TP_MCP_TOOLSET=full in the MCP server env to restore it."),
            }
        elif not handler or tool is None:
            result = {
                "isError": True,
                "error_code": "UNKNOWN_TOOL",
                "message": f"Unknown tool: {name}",
            }
        else:
            missing = [k for k in tool.input_schema.get("required", []) if k not in args]
            # FORK: normalise known aliases (tss -> tss_planned, ...) first, then
            # reject unknown keys instead of silently dropping them
            # (e.g. `tss` vs `tss_planned` used to return success with no effect).
            args, alias_notes = normalize_aliases(tool.input_schema.get("properties"), args)
            if alias_notes:
                logger.info("Tool %s: normalised aliases %s", name, alias_notes)
            unknown = sorted(set(args) - set(tool.input_schema.get("properties", {})))
            if missing:
                result = {
                    "isError": True,
                    "error_code": "INVALID_ARGS",
                    "message": f"Missing required argument(s) for {name}: {', '.join(missing)}",
                }
            elif unknown:
                allowed = sorted(tool.input_schema.get("properties", {}))
                result = {
                    "isError": True,
                    "error_code": "INVALID_ARGS",
                    "message": (
                        f"Unknown argument(s) for {name}: {', '.join(unknown)}. "
                        f"Allowed: {', '.join(allowed)}"
                    ),
                }
            else:
                result = await handler(args)
                # LOCAL PATCH: save_to — write full payload to file, return summary
                if save_to and not (isinstance(result, dict) and result.get("isError")):
                    result = _dump_and_summarize(name, result, save_to)
                # FORK 2026-10-03: say so on every result while the process runs old code.
                _stale = stale_notice() if name != "lo_version" else None
                if _stale and isinstance(result, dict):
                    result["_server_stale"] = _stale

        return [TextContent(type="text", text=json.dumps(result, indent=2))]

    except Exception as e:
        # FORK 2026-12-05: an expected failure with a fixed, secret-free message (lo_sth:
        # token expired, StrongTri unreachable) is an answer, not an internal error.
        if getattr(e, "lo_public", False) is True:
            logger.warning("Tool %s: %s", name, getattr(e, "error_code", "API_ERROR"))
            return [TextContent(type="text", text=json.dumps(
                {"isError": True, "error_code": getattr(e, "error_code", "API_ERROR"), "message": str(e)},
                indent=2, ensure_ascii=False))]
        logger.exception("Error in tool %s", name)
        # FORK 2026-11-17: "Check server logs" was a dead end — the logs are not readable
        # from the session that hit the error. Say what it was and keep the traceback.
        error_result = {
            "isError": True,
            "error_code": "API_ERROR",
            # str(e) stays out of the response on purpose (upstream contract: an exception
            # text can carry a secret). The class name and the log path are enough to find it.
            "message": f"An internal error occurred in {name} ({type(e).__name__}).",
            "error_type": type(e).__name__,
        }
        _log_path = _write_tool_error(name)
        if _log_path:
            error_result["error_log"] = _log_path
            error_result["message"] += f" Traceback: {_log_path}"
        else:
            error_result["message"] += " Check server logs."
        return [TextContent(type="text", text=json.dumps(error_result, indent=2))]
    finally:
        athlete_override.reset(token)


# ---------------------------------------------------------------------------
# SDK v2 protocol adapters + server construction
# ---------------------------------------------------------------------------

# MCP Apps: stamp _meta.ui.resourceUri onto app-bound tools and serve their
# ui:// HTML resources. Hand-rolled wiring per the adoption PRD (the SDK's
# Apps extension targets MCPServer only).
apps.stamp_tools(TOOLS)

_TOOLS_LIST_TTL_MS = 3600000  # TOOLS is a module-level constant; 1h freshness hint


async def _on_list_tools(ctx: ServerRequestContext, params: PaginatedRequestParams | None) -> ListToolsResult:
    return ListToolsResult(tools=await list_tools(), ttl_ms=_TOOLS_LIST_TTL_MS)


async def _on_call_tool(ctx: ServerRequestContext, params: CallToolRequestParams) -> CallToolResult:
    contents = await call_tool(params.name, params.arguments)
    return CallToolResult(content=list(contents))


async def _on_list_resources(
    ctx: ServerRequestContext, params: PaginatedRequestParams | None
) -> ListResourcesResult:
    return ListResourcesResult(
        resources=[Resource(**r) for r in apps.list_resources()],
        ttl_ms=_TOOLS_LIST_TTL_MS,
    )


async def _on_read_resource(ctx: ServerRequestContext, params: ReadResourceRequestParams) -> ReadResourceResult:
    found = apps.read_resource(str(params.uri))
    if found is None:
        raise ValueError(f"Unknown resource: {params.uri}")
    mime, html = found
    return ReadResourceResult(contents=[TextResourceContents(uri=params.uri, mime_type=mime, text=html)])


server = Server(
    "trainingpeaks-mcp",
    version=__version__,
    on_list_tools=_on_list_tools,
    on_call_tool=_on_call_tool,
    on_list_resources=_on_list_resources,
    on_read_resource=_on_read_resource,
)
server.extensions[apps.EXTENSION_ID] = {}


async def _validate_auth_on_startup() -> bool:
    """Validate authentication on server startup."""
    cred = await get_credential_async()
    if not cred.success or not cred.cookie:
        logger.warning("No credential stored. Run 'tp-mcp auth' to authenticate.")
        return False

    result = await validate_auth(cred.cookie)
    if result.is_valid:
        logger.info("Authentication valid (athlete_id: %s)", result.athlete_id)
        return True
    else:
        logger.warning("Authentication invalid: %s", result.message)
        return False


async def run_server_async() -> None:
    """Run the MCP server (async)."""
    logger.info("Starting TrainingPeaks MCP Server")
    if os.environ.get("TP_MCP_SKIP_STARTUP_VALIDATION") != "1":
        await _validate_auth_on_startup()

    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            server.create_initialization_options(),
        )


def run_server() -> int:
    """Run the MCP server (entry point)."""
    try:
        asyncio.run(run_server_async())
        return 0
    except KeyboardInterrupt:
        logger.info("Server stopped")
        return 0
    except Exception:
        logger.exception("Server error")
        return 1
