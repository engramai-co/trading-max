"""Resolve explicit broker connections when a refresh actually starts."""


def broker_profiles_loader(preferences, *, deployment_mode: str = "local_workstation"):
    def profiles():
        integrations = [
            item for item in preferences.list_integrations() if item.provider == "trading212"
        ]
        configured = [item for item in integrations if item.configured]
        if not configured and deployment_mode != "local_workstation":
            return ("invest", "isa")
        return tuple(
            sorted(item.profile for item in configured if item.enabled and not item.needs_secret)
        )

    return profiles
