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
        return "resident" if self.role == "resident" else "staff"

    @property
    def home(self):
        return "/resident/app" if self.role == "resident" else f"/staff/{self.role}"

    def public(self):
        return {**asdict(self), "portal": self.portal, "home": self.home}
