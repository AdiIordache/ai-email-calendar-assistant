# Cloud deployment, included by the Makefile in the repository's root. See deploy/gcp/README.md.

# "make help" greps every makefile. With more than one, grep writes the file name before each
# line, which hides the targets' names; -h leaves it out.
help: MAKEFILE_LIST := -h $(MAKEFILE_LIST)

.PHONY: deploy deploy-check destroy tunnel cloud-status cloud-logs

deploy: ## Deploy the last commit to Google Cloud, or roll it out: make deploy [ARGS=--allow-dev-bridge]
	@deploy/gcp/deploy.sh $(ARGS)

deploy-check: ## Test .env and the cloud project for make deploy; changes nothing
	@deploy/gcp/deploy.sh --check $(ARGS)

destroy: ## Remove the cloud deployment and its database (asks first; ARGS=--yes does not)
	@deploy/gcp/destroy.sh $(ARGS)

tunnel: ## Open the cloud dashboard and Temporal UI on localhost: make tunnel [ARGS=--db]
	@deploy/gcp/tunnel.sh $(ARGS)

cloud-status: ## Show the state of the VM and its containers
	@deploy/gcp/status.sh

cloud-logs: ## Show the worker's latest log lines from Cloud Logging: make cloud-logs [SINCE=1h]
	@SINCE=$(SINCE) deploy/gcp/logs.sh
