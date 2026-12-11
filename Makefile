.PHONY: test lint demo clean

PYTHON ?= python3
HARNESS = ./harness/bin/harness

test:
	$(PYTHON) -m unittest discover -s harness/tests -t harness -v

lint:
	$(HARNESS) lint

plan:
	$(HARNESS) plan

status:
	$(HARNESS) status

recover:
	$(HARNESS) recover

demo:
	$(HARNESS) run

clean:
	find harness -name '__pycache__' -type d -prune -exec rm -rf {} +
	find harness -name '*.pyc' -delete
