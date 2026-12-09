"""Storage for explicitly confirmed project memories."""

import re

from fastapi import APIRouter, HTTPException
from pydantic import Field

from .schemas import Identifier, UserScope
from .service import _search_text


class ProjectScope(UserScope):
    project: Identifier

    def key(self):
        return (*super().key(), self.project)


class ProjectFact(ProjectScope):
    id: Identifier
    text: str = Field(min_length=1, max_length=800)


class ProjectRef(ProjectScope):
    id: Identifier


class ProjectQuery(ProjectScope):
    query: str = Field(max_length=1024)
    limit: int = Field(default=8, ge=1, le=50)


class ProjectBatch(ProjectScope):
    ids: list[Identifier] = Field(max_length=20)


def migrate_projects(db):
    db.execute('''CREATE TABLE IF NOT EXISTS memory_project_facts (
        source TEXT NOT NULL, owner TEXT NOT NULL, project TEXT NOT NULL, id TEXT NOT NULL,
        version BIGINT NOT NULL DEFAULT 1, text TEXT,
        PRIMARY KEY(source,owner,project,id)
    )''')


def project_router(database):
    api = APIRouter(prefix='/projects')

    @api.post('/remember')
    def remember(fact: ProjectFact):
        with database.transaction(write=True) as db:
            db.execute('''INSERT INTO memory_project_facts(source,owner,project,id,text)
                VALUES(?,?,?,?,?) ON CONFLICT(source,owner,project,id) DO NOTHING''',
                       (*fact.key(), fact.id, fact.text))
            row = db.execute('''SELECT version,text FROM memory_project_facts
                WHERE source=? AND owner=? AND project=? AND id=?''', (*fact.key(), fact.id)).fetchone()
            if row['text'] is not None and row['text'] != fact.text:
                raise HTTPException(409, 'Project memory source conflicts with existing content')
        return {'id': fact.id, 'version': row['version'], 'active': row['text'] is not None}

    @api.post('/forget')
    def forget(ref: ProjectRef):
        with database.transaction(write=True) as db:
            db.execute('''INSERT INTO memory_project_facts(source,owner,project,id,version,text)
                VALUES(?,?,?,?,2,NULL) ON CONFLICT(source,owner,project,id) DO UPDATE SET
                version=memory_project_facts.version+1,text=NULL WHERE memory_project_facts.text IS NOT NULL''',
                       (*ref.key(), ref.id))
        return {'id': ref.id, 'active': False}

    @api.post('/search')
    def search(query: ProjectQuery):
        terms = set(re.findall(r'[a-z0-9]+|[\u3400-\u9fff]', _search_text(query.query)))
        with database.transaction() as db:
            rows = db.execute('''SELECT id,version,text FROM memory_project_facts
                WHERE source=? AND owner=? AND project=? AND text IS NOT NULL ORDER BY id''',
                              query.key()).fetchall()
        matches = []
        for row in rows:
            content = _search_text(row['text'])
            score = sum(word in content for word in terms)
            if score or not query.query.strip():
                matches.append((score, dict(row)))
        matches.sort(key=lambda match: -match[0])
        return {'hits': [row for _, row in matches[:query.limit]]}

    @api.post('/read')
    def read(request: ProjectBatch):
        if not request.ids:
            return {'hits': []}
        values = ','.join('?' for _ in request.ids)
        with database.transaction() as db:
            rows = db.execute(f'''SELECT id,version,text FROM memory_project_facts
                WHERE source=? AND owner=? AND project=? AND text IS NOT NULL AND id IN ({values})''',
                              (*request.key(), *request.ids)).fetchall()
        return {'hits': [dict(row) for row in rows]}

    return api
