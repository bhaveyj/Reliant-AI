# Reliant AI development workflow

- Work through one feature at a time using [the implementation plan](docs/implementation-plan.md). Update its status when the feature meets its acceptance checks.
- At the end of each iteration, run `python -m pip check`, `python -m reliant_ai doctor`, and `python -m pytest` in the project's virtual environment. Run any additional checks needed by the feature.
- Commit the changes for the completed iteration and push the branch to `origin` in the same turn. Check the GitHub Actions result for the pushed commit and report the commit and status. Follow any branch protection rules and use a pull request when required.
- Stage only the iteration's intended files. Keep credentials, local databases, and virtual environments out of Git. Preserve existing remote history.
