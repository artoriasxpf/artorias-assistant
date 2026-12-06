# Artorias Assistant

## Model-facing tool descriptions

- Describe what each tool does, the scope it applies to, and when the model should call it.
- For calls that commonly fail, include a valid request example and explain the common mistakes and how to avoid them.
- Use a Pydantic model for each tool request. Describe every field, including fields in nested models. Explain what it means, when to use it, and how it affects the call. State whether it is required, optional, or conditionally required. For conditionally required fields, name the condition explicitly.
- Keep tool-level and field-level descriptions complementary. Put workflow guidance and call examples in the tool description. Put parameter-specific rules in the field descriptions and avoid restating them at the tool level.
- Write model-facing descriptions and example explanations in concise English. Use actual field names and accepted values in examples.
