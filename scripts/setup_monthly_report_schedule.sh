#!/usr/bin/env bash
#
# Create (or update) the EventBridge rule that fires the monthly cost report on the
# 1st of every month by running a one-off ECS task:  python -m app.jobs.monthly_report
#
# This is the committed, reproducible definition of the schedule (see
# app/jobs/monthly_report.py) — run it once per environment instead of clicking
# through the AWS console. It is idempotent: re-running updates the rule/target.
#
# Fill the <...> values (ARNs/subnets/SG/container differ per deployment), then run.
# Requires the AWS CLI, authenticated with permission to manage EventBridge + pass
# the ECS execution role.
#
set -euo pipefail

# ── Fill these in ────────────────────────────────────────────────────────────
REGION="${AWS_REGION:-us-east-1}"
CLUSTER_ARN="<arn:aws:ecs:us-east-1:<ACCOUNT_ID>:cluster/default>"
TASK_DEF_ARN="<arn:aws:ecs:...:task-definition/social-media-finder:NN>"  # the API task def
CONTAINER_NAME="<container name in that task def>"
SUBNETS='["<subnet-aaa>","<subnet-bbb>"]'
SECURITY_GROUPS='["<sg-xxx>"]'
# Role EventBridge assumes to call ecs:RunTask + iam:PassRole on the task roles:
EVENTBRIDGE_ECS_ROLE_ARN="<arn:aws:iam::<ACCOUNT_ID>:role/eventbridge-ecs-runtask>"

RULE_NAME="smf-monthly-cost-report"
# 08:00 UTC on the 1st, 2nd AND 3rd. EventBridge does NOT retry an ECS task that
# exits non-zero, so a single SMTP/DB blip on the 1st would mean no report that
# month. The report's claim (report_log) is idempotent: the first success marks
# the month sent and the later days skip, so firing three days running gives a
# free retry with no risk of a duplicate email.
SCHEDULE="cron(0 8 1-3 * ? *)"
# ─────────────────────────────────────────────────────────────────────────────

if [[ "${CLUSTER_ARN}" == "<"* || "${TASK_DEF_ARN}" == "<"* ]]; then
  echo "ERROR: edit the <...> placeholders at the top of this script first." >&2
  exit 1
fi

echo "Creating/updating rule ${RULE_NAME} (${SCHEDULE}) in ${REGION}…"
aws events put-rule \
  --name "${RULE_NAME}" \
  --schedule-expression "${SCHEDULE}" \
  --state ENABLED \
  --description "Monthly Social Media Finder cost report (python -m app.jobs.monthly_report)" \
  --region "${REGION}"

# containerOverrides replaces the API command with the report CLI for this run.
read -r -d '' INPUT <<JSON || true
{"containerOverrides":[{"name":"${CONTAINER_NAME}","command":["python","-m","app.jobs.monthly_report"]}]}
JSON

aws events put-targets \
  --rule "${RULE_NAME}" \
  --region "${REGION}" \
  --targets "[{
    \"Id\": \"ecs-monthly-report\",
    \"Arn\": \"${CLUSTER_ARN}\",
    \"RoleArn\": \"${EVENTBRIDGE_ECS_ROLE_ARN}\",
    \"EcsParameters\": {
      \"TaskDefinitionArn\": \"${TASK_DEF_ARN}\",
      \"TaskCount\": 1,
      \"LaunchType\": \"FARGATE\",
      \"NetworkConfiguration\": {\"awsvpcConfiguration\": {
        \"Subnets\": ${SUBNETS},
        \"SecurityGroups\": ${SECURITY_GROUPS},
        \"AssignPublicIp\": \"ENABLED\"
      }}
    },
    \"Input\": $(printf '%s' "${INPUT}" | python3 -c 'import json,sys; print(json.dumps(sys.stdin.read()))')
  }]"

echo "Done. The report fires on the 1st; test now with:  aws events ... or run the task manually."
