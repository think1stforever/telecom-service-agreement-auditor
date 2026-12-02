ENV ?= dev

ENV_DIR := environments/$(ENV)
BACKEND_CONFIG := ../../backend-config/$(ENV).backend.hcl
SHARED_VARS := ../../shared.tfvars

.PHONY: help init validate plan apply destroy

help:
	@echo "Terraform helper targets (run from infra/terraform)"
	@echo ""
	@echo "Usage: make <target> ENV=<dev|stage|prod>"
	@echo ""
	@echo "Targets:"
	@echo "  init      terraform init with environment backend config"
	@echo "  validate  terraform validate"
	@echo "  plan      terraform plan with shared vars"
	@echo "  apply     terraform apply with shared vars"
	@echo "  destroy   terraform destroy with shared vars"

init:
	terraform -chdir=$(ENV_DIR) init -backend-config=$(BACKEND_CONFIG)

validate: init
	terraform -chdir=$(ENV_DIR) validate

plan: init
	terraform -chdir=$(ENV_DIR) plan -input=false -refresh=true -var-file=$(SHARED_VARS)

apply: init
	terraform -chdir=$(ENV_DIR) apply -var-file=$(SHARED_VARS)

destroy: init
	terraform -chdir=$(ENV_DIR) destroy -var-file=$(SHARED_VARS)
