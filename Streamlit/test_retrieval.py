"""Offline regression tests for cached Word passages and conversational retrieval."""
from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from docx import Document
import numpy as np

from ai_provider import AIConfig, MAX_PROMPT_CHARS
import database
from grounded_answer import EvidenceError, pack_prompt, validate_answer
import processing
from rag_service import DocumentRAG, _needs_conversation_context


TEMU = 'Temu давуу талуудыг гаргаж өг'
NAMED = 'Тэгвэл надад asa файлаас Temu.com давуу талуудыг нь гаргаад өг'
TRAVEL = ('«Албан томилолтын зардал олгох журмын тухай» тогтоолын 1-р заалтаар '
          'хоногийн хоолны зардлын хэмжээг ямар байгууллага тогтоох вэ?')
MEAL = '1. Хоногийн хоолны зардлын хэмжээг Сангийн яам тогтооно.'
LAND = 'газартай холбоотой мэдээлэл өгөөч'
CLAUSE = 'Иргэнд газар өмчлүүлэх тухай хуулиар газрын хэмжээг тогтооно.'
FOLLOW_UP = 'Тэр заалтыг тайлбарлаач'


def claims(lines):
    return {'status': 'answered', 'claims': [
        {'text': line, 'evidence': [{'source_id': 1, 'quote': line}]} for line in lines]}


class RetrievalTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.db = root / 'dms_system.db'
        database.init_db(self.db)
        self.bullets = [f'Боломж  {n} дугаар тайлбар.' for n in range(5)]
        records = []
        fixtures = [
            ('asa', ['ОЛОН УЛС УЛААНБААТАРЫН ИХ СУРГУУЛЬ', 'Улаанбаатар хотод хүргэлттэй.',
                     'Цахим худалдааны анхны үе шат 1990-ээд оны сүүлд эхэлсэн.',
                     'Temu.com', 'Давуу тал', *self.bullets, 'Сул тал', 'Удаан хүргэлт.',
                     'Alibaba.com', 'Давуу тал', 'Escrow үйлчилгээ.']),
            ('Албан томилолтын зардал олгох журмын тухай',
             ['Засгийн газрын тогтоол', MEAL, 'Монгол Улсын Засгийн газраас тогтоох нь:']),
            ('Газрын тухай хууль', [CLAUSE]),
            ('other', ['Temu.com', 'Давуу тал', 'Өөр баримтын мэдээлэл.']),
        ]
        for doc_id, (title, lines) in enumerate(fixtures, 1):
            record = dict(id=doc_id, title=title, file_path=f'{doc_id}.docx')
            records.append(record)
            doc = Document()
            for line in lines:
                doc.add_paragraph(line)
            doc.save(root / record['file_path'])
            with closing(database.open_database(self.db)) as conn, conn:
                conn.execute('INSERT INTO documents(id,title,file_path) VALUES (:id,:title,:file_path)', record)
            status, _, parts = processing.process_document(doc_id, root, path=self.db)
            self.assertEqual(status, 'ready')
            self.assertEqual([text for _, text in parts], lines)

        # Rebuild the index from the old paragraph cache. No re-upload or extraction.
        with patch('processing.extract') as extract, patch('semantic_search.encode', return_value=None):
            self.index = DocumentRAG(records, root)
        extract.assert_not_called()
        self.assertFalse(self.index.errors)

    def ask(self, question, selected, history, expected):
        with patch('grounded_answer.generate', return_value=claims(expected)) as generate:
            text, used = self.index.answer(question, selected_document_ids=selected,
                conversation_history=history, user_id=1, db_path=self.db, config=AIConfig())
        if not expected:
            generate.assert_not_called()
            self.assertFalse(used)
            return text, None
        generate.assert_called_once()
        self.assertEqual(text.count('[1]'), len(expected))
        self.assertEqual(len(used), 1)
        prompt = generate.call_args.args[1]
        self.assertLessEqual(len(prompt), MAX_PROMPT_CHARS)
        return text, json.loads(prompt.split('\n')[-1])

    def travel_turn(self):
        text, data = self.ask(TRAVEL, [1, 2, 3], [], [MEAL])
        self.assertEqual(data['sources'][0]['document_id'], 2)
        return [{'role': 'user', 'content': TRAVEL},
                {'role': 'assistant', 'content': text, 'sources': [{'document_id': 2}]}]

    def test_named_scope_and_exact_cited_bodies(self):
        history = self.travel_turn()
        for question, selected in [(NAMED, [4, 2, 1]), (TEMU, [1, 2, 3])]:
            _, data = self.ask(question, selected, history, self.bullets)
            self.assertEqual(data['previous_answer'], '')
            self.assertEqual(len(data['sources']), 1)
            source = data['sources'][0]
            self.assertEqual(source['document_id'], 1)
            self.assertIn('Temu.com · Давуу тал', source['location'])
            self.assertEqual(source['text'], '\n'.join(self.bullets))
        self.ask(NAMED, [2, 4], history, [])
        self.ask('asa файлаас кванткомпьютер', [1, 2], history, [])
        with self.assertRaises(EvidenceError):
            validate_answer(claims(['Temu.com · Давуу тал']), self.index.retrieve(TEMU, [1]))
        self.assertIn('1990', self.index.retrieve('Цахим худалдааны анхны үе шат', [1])[0].context_text)

    def test_topic_change_and_real_follow_up(self):
        history = self.travel_turn()
        self.assertFalse(_needs_conversation_context(LAND))
        self.assertFalse(_needs_conversation_context(NAMED))
        self.assertTrue(_needs_conversation_context(FOLLOW_UP))
        _, data = self.ask(LAND, [1, 2, 3], history, [CLAUSE])
        self.assertEqual(data['previous_user_questions'], [])
        self.assertEqual([s['document_id'] for s in data['sources']], [3])
        text, _ = self.ask(LAND, [1, 2], history, [])
        self.assertIn('олдсонгүй', text)
        self.ask('Кванткомпьютер', [1, 2], history, [])
        _, data = self.ask(FOLLOW_UP, [1, 2, 3], history, [MEAL])
        self.assertEqual(data['previous_user_questions'], [TRAVEL])
        self.assertEqual({s['document_id'] for s in data['sources']}, {2})
        self.ask(FOLLOW_UP, [1, 3], history, [])

    def test_affiliation_alone_is_not_evidence(self):
        self.ask('Олон улс Улаанбаатарын их сургуулийн талаар мэдээлэл өгөөч', [1], [], [])

    def test_semantic_constraints_and_no_lexical_fallback(self):
        # Tie every similarity so a neighbouring list would otherwise qualify.
        self.index.semantic_vectors = np.ones((self.index.chunk_count, 1))
        with patch('semantic_search.encode', return_value=np.ones((1, 1))):
            for mode in ('keyword', 'semantic', 'hybrid'):
                travel = self.index.retrieve(TRAVEL, [1, 2, 3], mode=mode)
                self.assertEqual({h.document_id for h in travel}, {2})
                hits = self.index.retrieve(NAMED, [1, 4], mode=mode)
                self.assertEqual([h.context_text for h in hits], ['\n'.join(self.bullets)])
                self.assertFalse(self.index.retrieve(LAND, [1, 2], mode=mode))
            self.index.semantic_vectors *= 0
            self.assertFalse(self.index.retrieve(TEMU, [1], mode='semantic'))

    def test_full_serialized_prompt_cap(self):
        from dataclasses import replace
        source = self.index.retrieve(TEMU, [1])[0]
        sources = [replace(source, title='Файл "\n' * 12, context_text='Үг "\\\n' * 500)] * 40
        data = dict(question='А' * 2000, previous_answer='"\n' * 400,
                    previous_user_questions=['\t\\' * 250] * 4)
        prompt, kept = pack_prompt('instructions\n' * 220, data, sources, 60000)
        self.assertTrue(22000 < len(prompt) <= MAX_PROMPT_CHARS)
        sent = json.loads(prompt.split('\n')[-1])['sources']
        self.assertLess(len(kept), len(sources))
        self.assertEqual([(s['id'], s['text']) for s in sent], [(s.number, s.context_text) for s in kept])
