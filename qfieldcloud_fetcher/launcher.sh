#!/usr/bin/env bash
if [[ -z "${BASH_VERSION:-}" ]]; then
  exec /usr/bin/env bash "$0" "$@"
fi
set -Eeuo pipefail

# --- resolve repo root ---
p="$(dirname "$(dirname "$(realpath "$0")")")"
cd "$p"

# --- env & dirs ---
set -a
source "$p/.env"
set +a
case "$#:${1:-}" in
  0:) FETCH_FLAG=--interactive ;;
  1:--dry-run) FETCH_FLAG=--dry-run ;;
  *) echo "Usage: $0 [--dry-run]" >&2; exit 2 ;;
esac
if [[ $FETCH_FLAG == --interactive && ! -t 0 ]]; then
  echo "Project selection requires a terminal. Use --dry-run for an unattended preview." >&2
  exit 2
fi
: "${DATA_PATH:?}" "${LOGS_PATH:?}" "${POETRY_PATH:?}"
mkdir -p "${DATA_PATH}" "${LOGS_PATH}"

# The fetch state, photo queue and staging directories are shared between runs.
exec 9>"${DATA_PATH}/.launcher.lock"
if ! flock -n 9; then
  echo "Cannot lock ${DATA_PATH} for this run (requires flock and no concurrent launcher)." >&2
  exit 1
fi
command -v jq >/dev/null || { echo "The launcher requires jq." >&2; exit 1; }

# Cross-platform ISO 8601 timestamp (UTC) — works on macOS & Linux
iso_ts() {
  if command -v gdate >/dev/null 2>&1; then
    gdate -Is
  else
    # BSD date: YYYY-MM-DDTHH:MM:SS+HHMM -> insert colon in offset
    date -u +"%Y-%m-%dT%H:%M:%S%z" | sed -E 's/([+-][0-9]{2})([0-9]{2})$/\1:\2/'
  fi
}

# --- pipeline logging setup ---
RUN_ID="$(date '+%Y%m%d-%H%M%S')-$$"
PIPELINE_LOG="${LOGS_PATH}/pipeline_${RUN_ID}.log"
ln -sf "$(basename "$PIPELINE_LOG")" "${LOGS_PATH}/pipeline_latest.log"

SUMMARY_JSON="$(mktemp "${LOGS_PATH}/fetch-summary.XXXXXXXX")"
exec 3>&1
COLOR=false
if [[ -t 3 && -z ${NO_COLOR:-} && ${TERM:-} != dumb ]]; then COLOR=true; fi
exec > >(tee -a "$PIPELINE_LOG") 2>&1

heading() {
  if [[ $COLOR == true ]]; then
    printf '\033[1;%sm%s\033[0m\n' "$1" "$2" >&3
    printf '%s\n' "$2" >> "$PIPELINE_LOG"
  else
    printf '%s\n' "$2"
  fi
}

START_TS="$(iso_ts)"
STATUS="started"
PROJECTS_SELECTED='[]'
DOWNLOADED_FILES=0
HAD_CHANGES=false

record_status() {
  local final_status="$1"
  local reason="${2:-}"
  local end_ts
  end_ts="$(iso_ts)"
  jq -cn --arg run "$RUN_ID" --arg start "$START_TS" --arg finished "$end_ts" \
    --arg status "$final_status" --arg reason "$reason" --argjson projects "$PROJECTS_SELECTED" \
    --argjson files "$DOWNLOADED_FILES" --argjson changes "$HAD_CHANGES" \
    '{run_id:$run,start:$start,end:$finished,status:$status,reason:$reason,projects_selected:($projects|join(",")),downloaded_files:$files,had_changes:$changes}' >> "${LOGS_PATH}/runs.jsonl"
}

on_err() {
  STATUS="failed"
  heading 31 "Pipeline failed at launcher line $BASH_LINENO"
  record_status "failed" "error"
}
trap on_err ERR

on_exit() {
  rm -f -- "$SUMMARY_JSON"
  # if not already recorded as failed/ok/skipped, mark as failed (unexpected exit)
  # shellcheck disable=SC2154
  if [[ "${STATUS}" == "started" ]]; then
    record_status "failed" "unexpected_exit"
  fi
}
trap on_exit EXIT

if [[ $FETCH_FLAG == --dry-run ]]; then
  heading 36 "QFieldCloud | Download preview"
else
  heading 36 "QFieldCloud | Choose projects to download and process"
  echo "Existing records and remote photos are kept unless you approve an overwrite or deletion."
fi
echo "Run log: ${PIPELINE_LOG}"

# --- housekeeping: prune logs if > 100 MB ---
SIZE_LIMIT_MB=100
FOLDER_SIZE_MB=$(du -sm "${LOGS_PATH}" | awk '{print $1}')
if (( FOLDER_SIZE_MB > SIZE_LIMIT_MB )); then
  echo "Logs folder ${FOLDER_SIZE_MB} MB > ${SIZE_LIMIT_MB} MB — pruning older logs"
  # delete only old pipeline_* logs; keep runs.jsonl
  find "${LOGS_PATH}" -maxdepth 1 -type f -name 'pipeline_*.log' -mtime +14 -print -delete || true
fi

scripts_folder="${p}/qfieldcloud_fetcher"

# --- helper to run a python script with per-script log + pipeline echo ---
run_script() {
  local script_basename="$1"; shift
  local logfile="$LOGS_PATH/${script_basename}.log"
  echo "--- $(iso_ts) :: running ${script_basename}.py $* ---"
  if ! "$POETRY_PATH" run python3 -u "${scripts_folder}/${script_basename}.py" "$@" 2>&1 | tee -a "$logfile"; then
    heading 31 "${script_basename} failed. See $logfile"
    STATUS="failed"
    record_status "failed" "script_failed:${script_basename}"
    exit 1
  fi
}

run_script fetcher "$FETCH_FLAG" --summary-file "$SUMMARY_JSON"

# Validate the entire handoff before using a project name as a path component.
jq -es 'length == 1 and (.[0] |
  (.had_changes | type == "boolean") and (.downloaded_files | type == "number" and . >= 0 and floor == .) and
  (.projects_selected | type == "array" and length == (unique | length) and
    all(.[]; type == "string" and length > 0 and . != "." and . != ".." and
      (explode | all(. >= 32 and . != 127 and . != 47 and . != 92)))) and
  (.had_changes == false or (.projects_selected | length > 0)))' "$SUMMARY_JSON" >/dev/null || {
  echo "Invalid fetch summary. No downstream stages will run." >&2
  exit 1
}
PROJECTS_SELECTED=$(jq -c '.projects_selected' "$SUMMARY_JSON")
DOWNLOADED_FILES=$(jq '.downloaded_files' "$SUMMARY_JSON")
HAD_CHANGES=$(jq '.had_changes' "$SUMMARY_JSON")
heading 36 "Projects ${PROJECTS_SELECTED} | files downloaded ${DOWNLOADED_FILES}"
if [[ $FETCH_FLAG == --dry-run || $HAD_CHANGES == false ]]; then
  STATUS="skipped"
  if [[ $FETCH_FLAG == --dry-run ]]; then
    record_status "$STATUS" "dry_run"
    echo "Preview complete. No downstream stages ran."
  else
    record_status "$STATUS" "no_changes"
    echo "Nothing selected for processing."
  fi
  exit 0
fi
[[ -f "$DATA_PATH/.qfc_changed" ]] || { echo "Missing fetch completion marker. Stopping." >&2; exit 1; }

stage() {
  step=$((step + 1))
  heading 36 "[$step/11] $project | $1"
}
selection_lines=$(jq -r '.projects_selected[]' "$SUMMARY_JSON")
while IFS= read -r project <&4; do
  step=0
  project_args=("--project=$project")
  stage "Clear this project's CSV staging folders"
  for root in "$DATA_PATH/raw_csv" "$DATA_PATH/formatted_csv"; do
    [[ ! -L $root ]] || { echo "Refusing cleanup under symbolic link $root" >&2; exit 1; }
    rm -rf -- "$root/$project"
  done
  stage "Stage raw photos in Nextcloud"
  run_script stage_to_nextcloud_raw "${project_args[@]}"
  stage "Export GeoPackages to CSV"
  run_script csv_generator "${project_args[@]}"
  stage "Format observations for Nextcloud"
  run_script csv_formatter "${project_args[@]}"
  stage "Check Directus fields"
  run_script fields_creator "${project_args[@]}"
  stage "Check existing samples and import observations"
  run_script db_updater "${project_args[@]}" --interactive
  stage "Link dried samples in Directus"
  run_script directus_link_maker "${project_args[@]}"
  stage "Rename photos"
  run_script pictures_renamer "${project_args[@]}"
  stage "Resize photos"
  run_script pictures_resizer "${project_args[@]}"
  stage "Write photo metadata"
  run_script pictures_metadata_editor "${project_args[@]}"
  stage "Review queued QFieldCloud photo deletions"
  run_script pictures_finalizer "${project_args[@]}" --interactive --keep-raw
done 4<<< "$selection_lines"

STATUS="ok"
record_status "ok" "completed"
heading 32 "Pipeline complete | ${PROJECTS_SELECTED} | ${PIPELINE_LOG}"
