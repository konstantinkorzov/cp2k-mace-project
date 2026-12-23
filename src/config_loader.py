#!/usr/bin/env python3
"""
Config loader with help strings.

The config.json format:
  {
    "param": {"value": <any>, "help": "<string>"},
    ...
  }
A "flat" form is also accepted, without help:
  {
    "param": <any>
  }

Access:
  cfg["param"]            -> value
  cfg.get("param", def)   -> value or default
  cfg.help("param")       -> help string or ""
  cfg.print_help()        -> print all parameters with help
  "param" in cfg          -> True/False
  cfg.raw                 -> source dict (values only)
"""

import json


class Config(dict):
    def __init__(self, values: dict, helps: dict):
        super().__init__(values)
        self._helps = helps

    def help(self, key: str) -> str:
        return self._helps.get(key, "")

    def print_help(self):
        print("\n" + "=" * 60)
        print("CONFIG PARAMETERS")
        print("=" * 60)
        for key in sorted(self._helps):
            val = self.get(key, "<missing>")
            if isinstance(val, dict) and isinstance(val.get("help"), dict):
                # Nested block (cluster): do not print the whole dict, its
                # parameters follow below with explanations.
                parts = ", ".join(f"{k}: {len(v)}" for k, v in val.items()
                                  if k != "help" and isinstance(v, dict))
                print(f"  {key} = <dict: {parts}>")
            else:
                print(f"  {key} = {val!r}")
            print(f"      {self._helps[key]}")
            # Nested help (for example cluster.value.help): one format for the
            # whole file - the comment lives next to the parameter in JSON.
            nested = val.get("help") if isinstance(val, dict) else None
            if isinstance(nested, dict):
                for section in sorted(nested):
                    items = nested[section]
                    if not isinstance(items, dict):
                        continue
                    for name in sorted(items):
                        print(f"      {section}.{name}: {items[name]}")
        print()

    @classmethod
    def load(cls, path: str, overlay_path: str | None = None) -> "Config":
        if overlay_path:
            from dftnet.core import local_config
            raw = local_config.load_config_doc(path, overlay_path)
        else:
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
        values = {}
        helps = {}
        for k, v in raw.items():
            if isinstance(v, dict) and "value" in v and "help" in v and len(v) <= 3:
                values[k] = v["value"]
                helps[k] = v["help"]
            else:
                # flat form - no help
                values[k] = v
        return cls(values, helps)
