from fwrouter_api.services.external_provider_registry import (
    explicit_external_client_provider_contracts,
)


def test_external_ingress_contracts_are_registered_generically(mesh_ingress) -> None:
    from fwrouter_api.services.external_provider_registry import external_ingress_provider_contracts
    contracts = external_ingress_provider_contracts()
    assert contracts == [mesh_ingress]
    for contract in contracts:
        assert contract["subject_type"] == "external_network_client"
        assert isinstance(contract["provider"], str) and contract["provider"]
        assert isinstance(contract["identity_kind"], str) and contract["identity_kind"]


def test_xray_provider_contract_stays_provider_specific() -> None:
    contracts = {
        str(contract["provider"]): contract
        for contract in explicit_external_client_provider_contracts()
    }

    assert contracts["xray"]["subject_type"] == "explicit_external_client"
    assert contracts["xray"]["implementation_kind"] == "xray"
    assert contracts["xray"]["runtime_binding"] == "xray_runtime_bindings"
