# S3 Log Lookup

Streamlit UI to browse application logs in S3 and search them by **x-id**.

Expected layout: `s3://bucket/<api-name>/<pod>/<year>/<month>/<day>/<log files>`
(plain text or `.gz`, both handled automatically).

## Features

**Content search** — enter any search term (x-id, order ID, error text), a date range, and optional API/pod filters. The app lists every file in scope, downloads and scans them concurrently (16 workers), and shows each matching file with the matching lines (±2 lines context). Click **View full file** to open it with an option to show only matching lines. Scans are capped at 500 files / 50 MB per file to keep cost and latency bounded — narrow the range if you hit the cap.

## Run locally

```bash
pip install -r requirements.txt
aws sso login   # or export AWS_PROFILE / credentials
streamlit run app.py
```

## Recommended AWS deployment (secured)

Best fit: **ECS Fargate behind an internal ALB**, with **Cognito (or your corporate IdP via OIDC) on the ALB** for login. No AWS keys anywhere — the task role grants read-only S3.

1. **Build & push the image**
   ```bash
   aws ecr create-repository --repository-name s3-log-lookup
   docker build -t s3-log-lookup .
   docker tag s3-log-lookup:latest <acct>.dkr.ecr.<region>.amazonaws.com/s3-log-lookup:latest
   aws ecr get-login-password | docker login --username AWS --password-stdin <acct>.dkr.ecr.<region>.amazonaws.com
   docker push <acct>.dkr.ecr.<region>.amazonaws.com/s3-log-lookup:latest
   ```

2. **IAM** — create a task role with `iam-policy.json` (replace `YOUR-LOG-BUCKET`). Read-only: `s3:ListBucket` + `s3:GetObject` only.

3. **ECS service** — Fargate task (0.5 vCPU / 1 GB is plenty), container port 8501, tasks in **private subnets** with no public IP. Reach S3 via a **VPC gateway endpoint** so traffic never leaves the VPC.

4. **ALB + authentication**
   - Internal ALB (or internet-facing only if you must), HTTPS listener with an ACM cert.
   - Add an `authenticate-oidc` or `authenticate-cognito` action **before** the forward rule — every request then requires SSO login. Works with Azure AD, Okta, Google Workspace, or a Cognito user pool.
   - ALB security group: allow 443 from your corporate CIDR/VPN only. Task security group: allow 8501 from the ALB SG only.
   - Target group health check path: `/_stcore/health`.

5. **Extras worth doing**
   - S3 bucket policy: `aws:SecureTransport` deny for non-TLS, and restrict `s3:GetObject` to the task role + admins.
   - CloudTrail S3 data events on the log bucket if you need an audit trail of who viewed what.
   - Session stickiness on the target group (Streamlit is stateful per session).

**Simpler alternative:** AWS **App Runner** connected to the ECR image (instance role = same IAM policy) — less setup, but auth/IP restriction options are weaker than ALB+OIDC. Fine for a quick internal pilot; use ECS+ALB for the secured production setup.

## Configuration knobs (top of `app.py`)

`MAX_SCAN_FILES` (500), `MAX_FILE_MB` (50), `SCAN_WORKERS` (16), `VIEWER_MAX_MB` (20), `MATCH_CONTEXT_LINES` (2).

## Notes

- If your APIs live under a subfolder (e.g. `logs/<api>/...`), set **Base prefix** in the sidebar.
- Time filter uses the object's LastModified timestamp; if your filenames encode timestamps instead, the file list still shows LastModified so you can eyeball it.
- x-id search cost: one GET per scanned file. A day of one API/pod is typically cheap; scanning "all APIs, all pods, 30 days" is what the 500-file cap protects you from.
