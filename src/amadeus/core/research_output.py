"""Validate research JSON; discard only unknown fields, never required content."""

import json

from pydantic import ValidationError

from .schemas import ResearchOutput


def validate_json_model(model, text: str):
    try:
        return model.model_validate_json(text), {"removed_extra_fields": 0}
    except ValidationError as original:
        errors = original.errors(include_url=False, include_context=False, include_input=False)
        # Type errors, missing content, invalid citations and malformed JSON are
        # not repaired by deleting data. Every remaining field is validated again.
        if not errors or len(errors) > 100 or any(error["type"] != "extra_forbidden" for error in errors):
            raise
        data = json.loads(text)
        for error in errors:
            location = error["loc"]
            parent = data
            try:
                for part in location[:-1]:
                    parent = parent[part]
                if not isinstance(parent, dict) or location[-1] not in parent:
                    raise original
                parent.pop(location[-1])
            except (KeyError, IndexError, TypeError):
                raise original from None
        # Do not log model-authored field names/values; either could contain a secret.
        return model.model_validate(data), {"removed_extra_fields": len(errors)}


def parse_research_output(text: str) -> tuple[ResearchOutput, dict]:
    return validate_json_model(ResearchOutput, text)
