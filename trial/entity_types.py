"""Entity types Graphiti extracts from pages, and the extraction instructions.

Graphiti uses each class's docstring as the type's description and its fields as
attributes to extract. Field names must not clash with EntityNode's own fields
(name, summary, uuid and so on). Anything that fits none of these types becomes
Graphiti's default Entity type.

Theme is not here: themes I create or confirm are the curated (modeled) layer and
are never produced by extraction.
"""

from pydantic import BaseModel, Field


class Topic(BaseModel):
    """A subject area or field the page is about, such as 'vector databases' or 'sourdough baking'."""


class Concept(BaseModel):
    """A specific idea, technique, method or claim discussed on the page, such as 'bi-temporal data model'."""


class Person(BaseModel):
    """A named person who is a subject of the page or an author whose work it discusses."""

    role: str | None = Field(None, description="What the person does or is known for, if stated")


class Organization(BaseModel):
    """A company, institution, project team, government body or community."""

    kind: str | None = Field(None, description="For example company, university, open-source project")


class Product(BaseModel):
    """A product, tool, library, service, model or dataset, such as 'Neo4j' or 'Graphiti'."""

    category: str | None = Field(None, description="For example database, Python library, LLM")


ENTITY_TYPES: dict[str, type[BaseModel]] = {
    "Topic": Topic,
    "Concept": Concept,
    "Person": Person,
    "Organization": Organization,
    "Product": Product,
}

EXTRACTION_INSTRUCTIONS = """\
The text is a web page the user read while browsing. Model what the page is about:
its subjects, the ideas it discusses, and the people, organizations and products it
covers. Ignore site navigation, cookie banners, ads, comment widgets, footers, related
links and other page furniture. Do not create entities for the website itself, the
user or generic words like 'article' or 'page'. When the page is a search results
page, the search terms say what the user was looking for: capture that as a Topic and
link it to the main results only when they clearly match.
"""
