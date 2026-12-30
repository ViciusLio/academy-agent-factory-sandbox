# Agent factory sandbox

A throwaway repository for one experiment of the Databricks Academy: **can agents change a data pipeline safely, with a human in charge?**

Synthetic data only. No workspace address, token or secret is ever written in a file here. This repository is public on purpose
(GitHub environments with required reviewers are free only for public repositories), so everything printed by a workflow is public too.

## The experiment in one paragraph

A person asks an agent: "ingest this new table". The agent queues the request, asks follow-up questions about the need, and asks for
permission to change the existing ingestion pipeline. The change travels through Git (request card, branch, pull request), is checked by rules,
is tested in the **test** environment, and reaches **prod** only after a human approval. Every step leaves a trace in Git.

See [docs/DESIGN.md](docs/DESIGN.md) for the flow, the five roles and what is real or simulated.

## Status

Nothing is built yet. This file and the design are the first commit.
