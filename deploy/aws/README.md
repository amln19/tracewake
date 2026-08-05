# AWS environment

This directory deploys one Tracewake environment: a VPC, an application load
balancer and WAF for tenants, a private HTTPS load balancer for workers,
ECS/Fargate services for the Go control plane and the Python worker, RDS
PostgreSQL for authoritative hosted state, a private versioned S3 bucket for
bundles and results, an SQS job queue with a dead-letter queue, ECR
repositories, Secrets Manager secrets, least-privilege IAM roles, and
CloudWatch log groups.

The same code runs locally against PostgreSQL and the filesystem store; nothing
here changes Tracewake semantics. Local recording, replay, verification, import,
export, and comparison never need this environment.

## What the operator must decide

Terraform state contains the database password and bootstrap tokens, so the S3
backend needs a private state bucket. Use a separate state key per environment.
Choose an account, region, public and worker-listener certificates, a public
rate limit, and a cost ceiling before deploying. The public listener redirects
HTTP to HTTPS. Set `public_base_url`
to the HTTPS URL of a DNS name covered by `certificate_arn` and point that
name at the public load balancer. The default AWS load balancer DNS name
cannot use a public ACM certificate. Set `worker_base_url` to the HTTPS origin
of a private DNS name resolvable from the VPC and covered by the worker
certificate. If you omit it, the certificate must cover the internal load
balancer DNS name. Set `worker_ca_pem` for a private or self-signed certificate.

`public_rate_limit` and `public_rate_limit_window_seconds` are deliberately
required. The [local harness](../../evidence/README.md) measures bursts
against a local stack. Set production limits from your own traffic.
AWS WAF supports 60, 120, 300, and 600 second windows and a minimum count of
10. Rate limiting is approximate. Choose values above measured legitimate
traffic, then adjust from observed demand.

Standing cost is dominated by the NAT gateway, two load balancers, the RDS
instance, the WAF web ACL, and the running Fargate tasks. Destroy the environment
when it is not in use.

## Deploy

Use Terraform 1.7 or later, the AWS CLI, and Docker. From the repository root,
export `AWS_REGION` and set `STATE_BUCKET` in your shell. Create a private
`environment.tfvars` file in this directory with the following values.
Replace the example values with your deployment settings.

```hcl
certificate_arn                  = "PUBLIC_ACM_CERTIFICATE_ARN"
worker_certificate_arn           = "WORKER_ACM_CERTIFICATE_ARN"
public_base_url                  = "https://tracewake.example.com"
worker_base_url                  = "https://worker.internal.example.com"
public_rate_limit                = 100
public_rate_limit_window_seconds = 60
```

Keep the variables file out of version control. After the first apply, point
the public and private DNS names at their respective load balancers. Read
the targets with `terraform output -raw public_load_balancer_dns` and
`terraform output -raw worker_load_balancer_dns`.

For a new environment, the first apply creates the infrastructure with both
services scaled to zero. The second starts them after the images are available.
Use a fresh tag for each build because ECR tags are immutable.

```sh
cd deploy/aws
export TF_VAR_region="$AWS_REGION"
export TF_VAR_image_tag="$(git rev-parse HEAD)"
terraform init \
  -backend-config="bucket=$STATE_BUCKET" \
  -backend-config="key=tracewake/prod.tfstate" \
  -backend-config="region=$AWS_REGION"
terraform apply -var-file=environment.tfvars -var control_plane_count=0 -var worker_count=0
```

The default `task_architecture` is ARM64. For subsequent releases, set
`TF_VAR_region` and a new `TF_VAR_image_tag` in `deploy/aws` and start here.
If you change the architecture for a release, set `platform` below to match
the new value before building.

```sh
control_plane=$(terraform output -raw control_plane_repository)
worker=$(terraform output -raw worker_repository)
tag="$TF_VAR_image_tag"
case "$(terraform output -raw task_architecture)" in
  ARM64)  platform=linux/arm64 ;;
  X86_64) platform=linux/amd64 ;;
  *) exit 1 ;;
esac
aws ecr get-login-password --region "$AWS_REGION" \
  | docker login --username AWS --password-stdin "${control_plane%%/*}"

docker build --platform "$platform" -f ../../controlplane/Dockerfile -t "$control_plane:$tag" ../..
docker build --platform "$platform" -f ../../Dockerfile.worker -t "$worker:$tag" ../..
docker push "$control_plane:$tag"
docker push "$worker:$tag"

terraform apply -var-file=environment.tfvars
```

The control-plane image includes the Amazon RDS root CA bundle. Its database
connection verifies the server certificate and hostname. Build this image
before applying the updated database URL to an existing environment.

Once both services are healthy, load the tenant token from Secrets Manager
and return to the repository root. This example assumes you recorded the
`good` run using **Inspect the runs yourself** in the [offline demo](../../README.md#try-the-offline-demo).

```sh
export TRACEWAKE_REMOTE_URL="$(terraform output -raw public_base_url)"
export TRACEWAKE_TOKEN="$(aws secretsmanager get-secret-value \
  --secret-id "$(terraform output -raw tenant_token_secret)" \
  --query SecretString --output text)"
cd ../..
uv run tracewake remote upload good
uv run tracewake remote runs
```

## Rotate token peppers

The control plane accepts the current pepper and the immediately previous
version. For tenant tokens, save the current pepper in `token_previous_pepper`
and increment `token_pepper_version` by one. Have Terraform generate the new
pepper and deploy the updated control plane.

```sh
terraform apply -var-file=environment.tfvars -replace=random_password.token_pepper
```

For workers, use `worker_previous_pepper`, `worker_pepper_version`, and
`random_password.worker_pepper`. Successful authentication updates the stored
verifier. Remove the previous pepper after all remaining credentials have
authenticated, rotated, been revoked, or expired.

ECS task definitions pin each Secrets Manager version. A Terraform change
to a secret version updates the affected service even if the image tag stays
the same.

The bootstrap tenant token is authoritative deployment configuration. If its
secret changes while its non-secret prefix stays the same, startup replaces
the stored verifier and the previous token stops authenticating.

## Schema migrations

The control plane applies embedded migrations at startup inside a migration
ledger and refuses to start against a schema newer than itself. A deploy is
therefore a migration: push the new image and update `image_tag`. Because the
database is only reachable from inside the VPC, run any manual inspection from
a task in the private subnets rather than opening the database to the internet.

The initial schema is applied once to a fresh database. Verify that the
service is healthy and the migration ledger contains version 1.

## Rollback

Use a point-in-time restore of the RDS instance to recover retained data.
The [down migration](../../contracts/postgres/0001_hosted_contracts.down.sql)
drops the hosted schema.

## Teardown

```sh
terraform destroy -var-file=environment.tfvars
```

The defaults allow Terraform to delete the artifact bucket and skip the final
database snapshot. Before storing tenant data, set
`database_skip_final_snapshot = false` and `database_deletion_protection = true`
in the variables file. Set `force_destroy = false` on the bucket in
[storage.tf](storage.tf).

## Observability

Both services write operational telemetry to standard output, which the awslogs
driver ships to the environment's CloudWatch log groups. Spans are one JSON
object per line in the OpenTelemetry span model; metrics are CloudWatch
embedded metric format, so they become metrics in `Tracewake/<environment>/…`
without a metrics agent or collector. This telemetry describes the services.

A job notification carries its W3C trace context, so one trace covers the
request that created a job, the outbox publication, the claim, the worker's
download, analysis, upload, and the artifact commit — across both languages.

[alarms.json](alarms.json) defines the alarms that [observability.tf](observability.tf)
provisions. The control-plane tests check each custom-namespace alarm
against the metrics the service actually emits. `alarm_actions` is empty by
default: alarm state is visible in CloudWatch without a notification target,
and the operator supplies one.

## Retention and deletion

The control plane enforces retention itself, because it is the only component
that knows what a successful job still references:

| Data | Retained |
| --- | --- |
| Input bundles and authoritative result artifacts | 90 days |
| Failed uploads and orphan attempt outputs | 24 hours |
| Idempotency records | 24 hours |
| Published notifications | 7 days |
| Audit records | 365 days |

Past its deadline an artifact stops appearing on its job and stops being
downloadable, and a run stops being readable, listable, and analysable. The
artifact row itself survives: it is the record of exactly what a job committed,
including digest, size, and object version, after the bytes are gone. Object
cleanup removes versions that the database no longer retains once the
object is at least 24 hours old.

`DELETE /v1/runs/{run_id}` is a tenant deletion request. It expires the run and
every artifact derived from it immediately, so the data stops being reachable
in the same transaction that records the request. Issued download grants
can remain usable until they expire. The cleanup pass checks the exact key
and version against the retained set before removing stored bytes. S3 lifecycle never expires
noncurrent versions on its own, because it cannot tell a superseded upload
from the immutable version PostgreSQL records as authoritative.

## Backup and disaster recovery

Authoritative hosted state is the RDS database. Automated backups are enabled
with `database_backup_retention_days` (7 by default), which also enables
point-in-time recovery. Artifacts live in a versioned bucket; their identity —
key and object version — is recorded in the database, so a database restore and
the bucket together describe a consistent system.

Choose a point between the earliest and latest restorable times reported by
RDS. Check the availability of referenced object versions before resuming work.
A restore creates a new instance.

To recover:

1. Restore the instance to the chosen time
   (`aws rds restore-db-instance-to-point-in-time`), or restore a snapshot.
2. Reconcile the restored instance with Terraform before applying. Import
   the restored instance under the database resource and match its identifier
   and settings in the configuration. Review the plan for replacement or
   deletion before proceeding. The new endpoint changes the database URL
   secret and the control-plane task definition.
3. Confirm the schema ledger matches the deployed image before admitting
   traffic. The control plane refuses to start against a newer schema.
4. Expect duplicate notifications for work that was in flight. Duplicate
   delivery cannot create duplicate authoritative work, and an attempt whose
   lease expired during the outage is fenced and retried.
5. Objects written after the restore point are orphans: no successful job
   references them, so retention removes them on schedule.

Do not restore the bucket to an earlier state independently of the database. A
successful job records the exact object version it committed; rolling objects
back without the database would leave a successful job referencing a version
that no longer exists.

The [evidence harness](../../evidence/README.md) tests a local PostgreSQL
restore in `backup_and_restore`. It compares row counts for runs, jobs,
artifacts, and audit records before and after the restore.

## Boundaries this environment enforces

* The database and the bucket have no public route; the bucket blocks public
  access and refuses non-TLS requests.
* Only the control-plane task role may read or write artifacts and publish
  notifications. Workers hold queue permissions only and reach objects through
  short-lived URLs the control plane issues.
* The worker API is published only through the internal HTTPS load balancer,
  which accepts traffic from the worker security group. TLS terminates at that
  trusted boundary; its HTTP target hop remains security-group isolated inside
  the VPC.
* The public load balancer is associated with a WAF per-source-IP rate rule.
  Its threshold and evaluation window are explicit environment inputs.
* Queue visibility and the database lease both start at 60 seconds. The worker
  extends visibility only after renewing its lease.
* The worker execution role reads only the worker token. The control-plane
  execution role reads the service secrets. Both services receive credentials
  through Secrets Manager.

## Artifact integrity in object storage

The Go SDK signs the `x-amz-checksum-sha256` upload header. The CLI and
worker send the headers supplied with the grant, so S3 can reject mismatched
bytes during upload. The control plane checks the exact object version, size,
and stored checksum again at commit. Older objects without a stored checksum
use the bounded read fallback up to `MaxVerifiedReadSize`.

Worker completion hashes every result and companion up to the 64 MiB limit.
Mandatory validation checks each input bundle against its declared digest
before the run becomes ready.
