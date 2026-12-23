# Объекты, вынесенные в отдельный файл для избежания рекурсивных импортов

CATEGORIES = {
    "Anomaly",
    "Biology",
    "Cloud",
    "Geology",
    "Guardian",
    "Human",
    "Other",
    "Planets",
    "Ring",
    "Thargoid",
    "Tourist",
    "None"
}


class _DataItem:
    def __init__(self, module_qualname: str, category: str, location: str, text: str):
        self.m_qualname = module_qualname
        self.category = category
        self.location = location
        self.text = text

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, _DataItem):
            return NotImplemented
        if self.category != other.category:
            return self.category < other.category
        if self.location != other.location:
            return self.location < other.location
        return self.text < other.text

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, _DataItem):
            return NotImplemented
        # одинаковую инфу из разных модулей будем считать равной - это нужно для упрощения кода ui
        return (self.category, self.location, self.text) == (other.category, other.location, other.text)

    def __hash__(self) -> int:
        # аналогично - модуль-источник не будет давать уникальности
        return hash((self.category, self.location, self.text))
