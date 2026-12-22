"""Recreating the populations and clients of an uploaded HPC experiment.

A platform that imports the inputs of a run (configurations and populations, no database) calls
:func:`restore_uploaded_clients` after registering the experiment: the runtime already reads the uploaded files, so only
the rows of the admin database are written. Every ``client_{name}-{population}.json`` becomes a client again. A failure
leaves neither rows nor renamed files behind.
"""

import json
import os
from typing import Any, Callable, Optional

from sqlalchemy import delete, func, select

from y_web import db
from y_web.src.agents.custom_features import (
    agent_ext_entries_from_population_agent_payload,
    feature_entries_from_population_agent_payload,
    replace_agent_custom_features,
)
from y_web.src.content.cover_images import random_cover_image_url
from y_web.src.models import (
    ActivityProfile,
    Agent,
    Agent_Custom_Feature,
    Agent_Ext,
    Agent_Population,
    Agent_Profile,
    Client,
    Client_Execution,
    Page,
    Page_Population,
    Population,
    Population_Experiment,
)

from . import _upload as uploaded

DEFAULT_SLOTS_PER_DAY = 24
DEFAULT_HOURS = "9,10,11,12,13,14,15,16,17"


def _read(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def _write(path, payload):
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, ensure_ascii=False)


def _client_plan(exp_dir):
    """``[(client name, population name, file name, configuration)]`` of the client files."""
    plan = []
    for file_name in sorted(os.listdir(exp_dir)):
        if not (file_name.startswith("client_") and file_name.endswith(".json")):
            continue
        try:
            config = _read(os.path.join(exp_dir, file_name))
        except (OSError, ValueError):
            continue
        name = config.get("client_name") if isinstance(config, dict) else None
        prefix = f"client_{name}-"
        if name and file_name.startswith(prefix):
            plan.append((str(name), file_name[len(prefix) : -5], file_name, config))
    return plan


def _agents_of(document):
    agents = document.get("agents") if isinstance(document, dict) else None
    if not isinstance(agents, list) or not agents:
        raise ValueError("the population file has no agents")
    return agents


def _names_of(population_id):
    """Names of the agents and pages of a population."""
    agents = db.session.scalars(
        select(Agent.name)
        .join(Agent_Population, Agent_Population.agent_id == Agent.id)
        .where(Agent_Population.population_id == population_id)
    ).all()
    pages = db.session.scalars(
        select(Page.name)
        .join(Page_Population, Page_Population.page_id == Page.id)
        .where(Page_Population.population_id == population_id)
    ).all()
    return set(agents) | set(pages)


def _activity_profile(name, hours):
    if not name:
        return None
    profile = db.session.scalars(select(ActivityProfile).filter_by(name=name)).first()
    if profile is None:
        profile = ActivityProfile(name=name, hours=hours.get(name) or DEFAULT_HOURS)
        db.session.add(profile)
        db.session.flush()
    return profile.id


def _add_page(payload, population_id, hours):
    name = uploaded.agent_name(payload)
    page = db.session.scalars(select(Page).filter_by(name=name)).first()
    if page is None:
        page = Page(
            name=name,
            descr="",
            page_type="",
            feed=payload.get("feed_url") or "",
            keywords="",
            pg_type=payload.get("type") or "",
            leaning=payload.get("leaning") or "",
            logo="",
            activity_profile=_activity_profile(payload.get("activity_profile"), hours),
        )
        db.session.add(page)
        db.session.flush()
    db.session.add(Page_Population(page_id=page.id, population_id=population_id))


def _add_agent(payload, population_id, hours):
    agent = Agent(
        name=uploaded.agent_name(payload),
        ag_type=payload.get("type") or "",
        **{
            field: payload.get(field)
            for field in (
                "age",
                "leaning",
                "oe",
                "co",
                "ex",
                "ag",
                "ne",
                "language",
                "education_level",
                "nationality",
                "toxicity",
                "gender",
                "archetype",
            )
        },
        round_actions=payload.get("round_actions", 3),
        crecsys=payload.get("rec_sys", payload.get("recsys_type")),
        frecsys=payload.get("frec_sys", payload.get("frecsys_type")),
        profile_pic="",
        cover_image=payload.get("cover_image") or random_cover_image_url(),
        daily_activity_level=payload.get("daily_activity_level", 1),
        profession=payload.get("profession") or "",
        activity_profile=_activity_profile(payload.get("activity_profile"), hours),
    )
    db.session.add(agent)
    db.session.flush()
    if payload.get("prompts"):
        db.session.add(Agent_Profile(agent_id=agent.id, profile=payload["prompts"]))
    entries = feature_entries_from_population_agent_payload(payload)
    if entries:
        replace_agent_custom_features(agent.id, entries)
    for entry in agent_ext_entries_from_population_agent_payload(payload):
        db.session.add(Agent_Ext(agent_id=agent.id, **entry))
    db.session.add(Agent_Population(agent_id=agent.id, population_id=population_id))


def _new_population(name, document, hours):
    from y_web.routes.admin.sub.populations import _unique_population_name

    population = Population(name=_unique_population_name(name), descr="")
    db.session.add(population)
    db.session.flush()
    for payload in _agents_of(document):
        add = _add_page if payload.get("is_page", 0) == 1 else _add_agent
        add(payload, population.id, hours)
    population.size = len(_agents_of(document))
    db.session.commit()
    return population


def _remove_population(population_id):
    """Undo a population created here (pages stay: they are shared by name)."""
    ids = db.session.scalars(
        select(Agent_Population.agent_id).where(
            Agent_Population.population_id == population_id
        )
    ).all()
    db.session.execute(
        delete(Agent_Population).where(Agent_Population.population_id == population_id)
    )
    for start in range(0, len(ids), 500):
        chunk = ids[start : start + 500]
        for model in (Agent_Custom_Feature, Agent_Ext, Agent_Profile):
            db.session.execute(delete(model).where(model.agent_id.in_(chunk)))
        db.session.execute(delete(Agent).where(Agent.id.in_(chunk)))
    db.session.execute(
        delete(Page_Population).where(Page_Population.population_id == population_id)
    )
    db.session.execute(delete(Population).where(Population.id == population_id))


def _rename_population_files(exp_dir, plan, old, new, renamed):
    """The runtime finds its files by the population name: follow the name the population got."""
    moves = [(f"{old}.json", f"{new}.json")]
    for index, (client, population, file_name, config) in enumerate(plan):
        if population != old:
            continue
        for key in ("population_file", "agents_file"):
            if config.get(key) == f"{old}.json":
                config[key] = f"{new}.json"
        target = f"client_{client}-{new}.json"
        _write(os.path.join(exp_dir, file_name), config)
        moves.append((file_name, target))
        plan[index] = (client, new, target, config)
    for source, target in moves:
        if os.path.exists(os.path.join(exp_dir, target)):
            raise FileExistsError(target)
        os.rename(os.path.join(exp_dir, source), os.path.join(exp_dir, target))
        renamed.append((source, target))


def _client_row(exp, name, population_id, config, languages):
    simulation = config.get("simulation") or {}
    llm = config.get("llm") or {}
    days = config.get("num_days", simulation.get("num_days"))
    days = -1 if days is None else int(days)
    slots = int(
        config.get("num_slots_per_day")
        or simulation.get("num_slots_per_day")
        or DEFAULT_SLOTS_PER_DAY
    )
    client = Client(
        name=name,
        descr="",
        id_exp=exp.idexp,
        population_id=population_id,
        prompt_language=languages.get(name) or exp.prompt_language,
        days=days,
        llm=llm.get("model"),
        llm_api_key=llm.get("api_key") or "NULL",
        status=0,
    )
    db.session.add(client)
    db.session.flush()
    db.session.add(
        Client_Execution(
            client_id=client.id,
            elapsed_time=0,
            last_active_hour=-1,
            last_active_day=-1,
            expected_duration_rounds=-1 if days < 0 else days * slots,
        )
    )


def restore_uploaded_clients(
    exp: Any,
    exp_dir: str,
    register_population: Optional[Callable[[str, str, dict], Any]] = None,
) -> int:
    """Recreate the populations and clients described by the files of ``exp_dir``.

    ``register_population(name, description, document)`` is the platform's own way of storing a population document;
    without it the common agent fields, pages and custom features are stored. A population that already exists with the
    same members is reused. Returns the number of clients; raises when they cannot be restored.
    """
    plan = _client_plan(exp_dir)
    if not plan:
        return 0
    try:
        languages = _read(os.path.join(exp_dir, "prompt_language.json"))["clients"]
    except (OSError, ValueError, KeyError, TypeError):
        languages = {}

    created, renamed, populations = [], [], {}
    try:
        for name in sorted({item[1] for item in plan}):
            document = _read(os.path.join(exp_dir, f"{name}.json"))
            members = {uploaded.agent_name(agent) for agent in _agents_of(document)}
            existing = db.session.scalars(
                select(Population).filter_by(name=name)
            ).first()
            if existing is not None and _names_of(existing.id) == members:
                population = existing
            else:
                hours = {}
                for item in plan:
                    simulation = item[3].get("simulation") or {}
                    hours.update(simulation.get("activity_profiles") or {})
                if register_population is None:
                    population = _new_population(name, document, hours)
                else:
                    population = register_population(name, "", document)
                created.append(population.id)
                if population.name != name:
                    _rename_population_files(
                        exp_dir, plan, name, population.name, renamed
                    )
            populations[population.name] = population.id

        for population_id in populations.values():
            db.session.add(
                Population_Experiment(id_exp=exp.idexp, id_population=population_id)
            )
        for client, population, _file, config in plan:
            _client_row(exp, client, populations[population], config, languages)
        db.session.commit()
    except Exception:
        db.session.rollback()
        for population_id in created:
            _remove_population(population_id)
        db.session.commit()
        for source, target in reversed(renamed):
            os.replace(os.path.join(exp_dir, target), os.path.join(exp_dir, source))
        raise
    return len(plan)
