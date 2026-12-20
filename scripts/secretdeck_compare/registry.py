"""Validate a metadata-only desired-state registry. No backend or value operations."""
import argparse
import json
import re
from pathlib import Path

ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}")
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
PLATFORMS = {"windows", "nas", "github", "macos"}
SCOPES = {"global", "family", "repository", "device", "environment", "workload"}

def require(condition, code):
    if not condition:
        raise ValueError(code)

def token(value, pattern=ID):
    return isinstance(value, str) and pattern.fullmatch(value) is not None

def validate(doc):
    require(isinstance(doc, dict) and set(doc)=={"schema","entries"}, "invalid_document_fields")
    require(doc["schema"]=="secret-deck-registry-v1" and isinstance(doc["entries"],list), "invalid_schema")
    ids, bindings, scoped_names = set(), set(), set()
    for entry in doc["entries"]:
        require(isinstance(entry,dict) and set(entry)=={"id","name","kind","owner","scope","scope_id","state","targets"}, "invalid_entry_fields")
        require(all(token(entry[k]) for k in ("id","owner","scope_id")) and token(entry["name"],NAME), "invalid_identifier")
        require(entry["id"] not in ids, "duplicate_id")
        ids.add(entry["id"])
        require(entry["kind"] in ("secret","config") and entry["scope"] in SCOPES and entry["state"] in ("planned","active","disabled","revoked"), "invalid_enum")
        key=(entry["scope"],entry["scope_id"].casefold(),entry["name"].upper())
        require(key not in scoped_names,"duplicate_scoped_name")
        scoped_names.add(key)
        require(isinstance(entry["targets"],list),"invalid_targets")
        for target in entry["targets"]:
            require(isinstance(target,dict) and set(target)=={"platform","consumer","environment","name"},"invalid_target_fields")
            require(target["platform"] in PLATFORMS and token(target["consumer"]) and token(target["environment"]) and token(target["name"],NAME),"invalid_target")
            binding=(target["platform"],target["consumer"].casefold(),target["environment"].casefold(),target["name"].upper())
            require(binding not in bindings,"duplicate_target_binding")
            bindings.add(binding)
    return {"schema":doc["schema"],"entries":len(ids),"target_bindings":len(bindings),"valid":True,"values_loaded":False}

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("registry",type=Path)
    a=parser.parse_args()
    try:
        with a.registry.open(encoding="utf-8") as f:
            doc=json.load(f)
        print(json.dumps(validate(doc),indent=2))
    except (OSError,ValueError,TypeError,KeyError) as e:
        # Do not echo file contents or exception text.
        parser.exit(1,"Registry invalid or inaccessible; no values printed.\n")

if __name__=="__main__":
    main()