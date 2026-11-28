from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class Principal:
    id: str
    username: str
    name: str
    role: str
    unit_id: str | None = None
    technician_id: str | None = None

    @property
    def portal(self):
        return self.role

    @property
    def home(self):
        return f"/{self.portal}/app"

    def public(self):
        return {**asdict(self), "portal": self.portal, "home": self.home}
