# Testing on AWS

RustFS covers most things. These tests cover what it can't: whether the documented IAM policy is enough, and whether separate Lambda instances get along.

You deploy a small stack once, by hand. After that, a GitHub workflow uploads the code and runs the tests, but only when you start and approve it.

## Setup

You'll need Node, `uv`, and AWS credentials that can create IAM roles. A separate AWS account is safest.

**1. Create the GitHub environment first.** The approval rule lives there. In the repo's Settings → Environments, add `aws-test`, then:

- Required reviewers: you
- Deployment branches: `main` only
- Untick "Allow administrators to bypass configured protection rules"

**2. Deploy the stack:**

```shell
cd aws
npx aws-cdk@2 bootstrap   # once per account and region
npx aws-cdk@2 deploy -c budget_email=you@example.com
```

| Option | |
|---|---|
| `-c budget_email=...` | Email you when the account's monthly spend passes $5. It's only a warning, nothing gets stopped |
| `-c oidc_provider=existing` | Use this if the account already trusts GitHub Actions, as AWS only allows one provider |
| `-c reserved_concurrency=0` | Use this if the deploy fails on reserved concurrency, which it will on new accounts with a low limit |

Pass the same options every time you deploy. Leaving one out undoes it.

**3. Point GitHub at it.** On the `aws-test` environment, add:

- Secret `AWS_ROLE_ARN`: the `GitHubRoleArn` printed by the deploy
- Variable `AWS_REGION`: where you deployed it

## Running

Actions → Test on AWS → Run workflow, then approve it. The workflow has to be on `main` before it shows up.

Or skip GitHub and use your own credentials:

```shell
make test-aws
```

## Who can do what

- **Strangers and forks:** nothing. They can't start the workflow, and AWS only trusts jobs in this repo's `aws-test` environment.
- **The workflow:** can update and invoke this one Lambda. It can't create anything.
- **The Lambda:** can read and write `runs/*` in the test bucket, and write its own logs. It has no public URL.
- **Costs:** at most 5 copies run at once, for up to 30 seconds each. Test data is deleted after a day or so.

Anything merged to `main` runs with that access once you approve it, so look at what's changed first.

## Removing it

```shell
cd aws && npx aws-cdk@2 destroy
```

This empties and deletes the bucket too. If the stack created the GitHub provider, that goes as well, along with anything else in the account relying on it.
