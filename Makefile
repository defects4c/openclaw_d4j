.PHONY: help smoke run-single run-batch summarize clean
# OpenClaw / DeepSeek-v4-flash APR pipeline for Defects4J.
# Source deepseek.sh first to load OPENAI_BASE_URL / OPENAI_API_KEY / OPENCLAW_MODEL.

D4J_URL     ?= http://127.0.0.1:8091
WORKSPACE   ?= /data/wj/wj_code/defects4c_dirs/defects4j_docker_web/d4j-workspace
OUTPUT_DIR  ?= ./d4j_results
MODEL       ?= deepseek-v4-flash
MAX_SAMPLES ?= 5
TEMPERATURE ?= 0.7
THREADS     ?= 4
BUG         ?= Chart:1
BUGFILE     ?= bugs_113.txt
MAX_INSTANCES ?= 10000

help:
	@echo "OpenClaw + DeepSeek-v4-flash APR for Defects4J"
	@echo ""
	@echo "First: source deepseek.sh   # exports OPENAI_BASE_URL / OPENAI_API_KEY / OPENCLAW_MODEL"
	@echo ""
	@echo "Targets:"
	@echo "  smoke              — Verify docker + DeepSeek + checkout connectivity"
	@echo "  run-single BUG=..  — Repair a single bug, e.g. BUG=Chart:1"
	@echo "  run-batch BUGFILE= — Repair every bug in BUGFILE (default bugs_113.txt)"
	@echo "  summarize          — Re-aggregate result.json from per_bug/*"
	@echo "  clean              — Remove $(OUTPUT_DIR)"
	@echo ""
	@echo "Common variables (override on the command line):"
	@echo "  MODEL=$(MODEL)  MAX_SAMPLES=$(MAX_SAMPLES)  THREADS=$(THREADS)"

smoke:
	python3 smoke_test.py --bug $(BUG) --d4j-url $(D4J_URL) --workspace $(WORKSPACE) --model $(MODEL)

run-single:
	python3 openclaw_repair.py --bug $(BUG) \
		--d4j-url $(D4J_URL) --workspace $(WORKSPACE) \
		--model $(MODEL) --max-samples $(MAX_SAMPLES) --temperature $(TEMPERATURE) \
		--output-dir $(OUTPUT_DIR)

run-batch:
	python3 run_d4j.py --bug-list $(BUGFILE) \
		--max-instances $(MAX_INSTANCES) --threads $(THREADS) \
		--d4j-url $(D4J_URL) --workspace $(WORKSPACE) \
		--model $(MODEL) --max-samples $(MAX_SAMPLES) --temperature $(TEMPERATURE) \
		--output-dir $(OUTPUT_DIR)

summarize:
	@python3 -c "from run_d4j import aggregate; from pathlib import Path; import json,sys; \
	out=Path('$(OUTPUT_DIR)/$(MODEL)_s$(MAX_SAMPLES)'); \
	s=aggregate(out); (out/'result.json').write_text(json.dumps(s,indent=2)); \
	print(json.dumps({k:v for k,v in s.items() if k!='rows'}, indent=2))"

clean:
	rm -rf $(OUTPUT_DIR)
