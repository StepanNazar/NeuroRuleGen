from neurorulegen.ai_configuration import providers


def test_gemini_adapter_is_discovered_from_its_class():
    adapter = providers.AIProviderRegistry.get_adapter("google_gemini")

    assert adapter.display_name == "Google Gemini Developer API"
    assert adapter in providers.AIProviderRegistry.get_adapters()


def test_gemini_adapter_passes_model_and_project_key(monkeypatch):
    constructor_args = {}

    def fake_chat_model(**kwargs):
        constructor_args.update(kwargs)
        return object()

    monkeypatch.setattr(providers, "ChatGoogleGenerativeAI", fake_chat_model)

    model = providers.AIProviderRegistry.create_chat_model(
        provider_name="google_gemini",
        model_identifier="gemini-3.1-pro-preview",
        api_key="project-key",
        config={},
    )

    assert model is not None
    assert constructor_args == {
        "model": "gemini-3.1-pro-preview",
        "api_key": "project-key",
    }
