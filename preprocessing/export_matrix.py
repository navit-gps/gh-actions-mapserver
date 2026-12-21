#!/bin/python3
import os
import json
import pathlib

json_contant=json.dumps(list(map(lambda x:str(x.relative_to("countries")),list(pathlib.Path("countries").rglob("*.pbf")))))
pathlib.Path(os.environ.get("GITHUB_OUTPUT","dummy.txt")).write_text(f"matrix={json_contant}")