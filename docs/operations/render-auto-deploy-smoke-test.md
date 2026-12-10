# Render automatic deployment verification

This document records the expected deployment flow for the Stella service.

- Pull request previews are temporary environments and do not update production.
- Merging a pull request into `main` creates a commit on the production branch.
- The production Render service is configured to deploy on each commit to `main` (`autoDeployTrigger: commit`).
- GitHub Actions checks continue to run independently; with the `commit` trigger, their result does not gate the Render deployment.

This note is operational documentation only. It does not change application code, dependencies, environment variables, or Render service configuration.
