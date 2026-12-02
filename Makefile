.PHONY: install test exhaust demo serve reset-db

PY ?= python3
PORT ?= 8000
DB ?= /workspace/state/workshop.db

install:
	$(PY) -m pip install -e .

test:
	$(PY) -m unittest discover -s tests -t . -v

exhaust:
	$(PY) -m typeworkshop exhaust examples/small_box.json --out state/exhaust_report.json

demo:
	bash scripts/run_exhaustive.sh

serve:
	bash start.sh

demo-http:
	bash scripts/demo_http.sh

reset-db:
	rm -f $(DB) $(DB)-wal $(DB)-shm
