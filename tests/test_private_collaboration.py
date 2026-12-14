import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from modules import content_processor as processor
from modules.private_bundle import build_bundle, PrivateBundleError
from modules.private_policy import collect_private_sources, public_paths, clean_public_outputs
from tests.test_private_bundle import decrypt


class CollaborationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.vault = self.root / 'vault'
        self.notes = self.vault / '2 Notes'
        self.shared = self.notes / 'shared'
        (self.shared / 'path/nested/attachments').mkdir(parents=True)
        (self.shared / 'coding').mkdir()
        (self.notes / 'AI').mkdir()
        (self.vault / '.obsidian').mkdir()
        (self.vault / '.obsidian/app.json').write_text('{"attachmentFolderPath":"./attachments"}')
        self.note = self.shared / 'path/nested/Secret.md'
        self.note.write_text('## Heading\n\n- Private list\n\n$$x^2$$\n\n```run-python\nraise RuntimeError("NEVER RUN")\n```\n')
        (self.shared / 'coding/Link.md').write_text('[[Secret]]\n')
        (self.notes / 'AI/Public.md').write_text('Public source\n')
        self.config = {
            '_source_repo_dir': str(self.vault), 'source': {'notes_subdir': '2 Notes'},
            'private_space': {'enabled': True, 'source_dir': 'shared',
                              'password_env': 'PRIVATE_FIXTURE_PASSWORD',
                              'retired_vault_paths': ['2 Notes/coding', 'personal/old.md']},
            'output': {'static_dir': str(self.root / 'static'), 'content_dir': str(self.root / 'content')},
            'processing': {'image_handling': {'target_static_dir': str(self.root / 'static')}},
        }
        self.git('init', '-q')
        self.git('config', 'user.name', 'Fixture')
        self.git('config', 'user.email', 'fixture@example.invalid')
        self.commit('Initial private fixture')
        self.env = patch.dict(os.environ, {'PRIVATE_FIXTURE_PASSWORD': 'test-only-password'})
        self.env.start()
        self.addCleanup(self.env.stop)

    def git(self, *args):
        return subprocess.check_output(['git', '-C', str(self.vault), *args], stderr=subprocess.DEVNULL)

    def commit(self, message):
        self.git('add', '-A')
        self.git('commit', '-qm', message)

    def build(self):
        build_bundle(self.notes, self.config)
        text = (self.root / 'static/private-space/bundle.json').read_text()
        for secret in ('Private list', 'Secret.md', 'Fixture', 'test-only-password'):
            self.assertNotIn(secret, text)
        return decrypt(json.loads(text))

    def test_recursive_tree_crud_history_and_nonexecuted_code(self):
        self.assertEqual(public_paths(self.notes, self.config), ['AI/Public.md'])
        initial = self.build()
        self.assertEqual({f['name'] for f in initial['folders']}, {'coding', 'path/nested'})
        html = ''.join(n['html'] for f in initial['folders'] for n in f['notes'])
        self.assertIn('NEVER RUN', html)
        self.note.write_text('Updated private body\n')
        self.commit('Edit existing note')
        new = self.shared / 'path/New.md'
        new.write_text('A new private note\n')
        self.commit('Add new note')
        renamed = self.shared / 'path/Renamed.md'
        new.rename(renamed)
        self.commit('Rename private note')
        self.note.unlink()
        self.commit('Delete private note')
        final = self.build()
        texts = ''.join(n['html'] for f in final['folders'] for n in f['notes'])
        self.assertNotIn('Updated private body', texts)
        self.assertIn('A new private note', texts)
        changes = final['recent_changes']
        self.assertEqual([c['type'] for c in changes[:4]], ['deleted', 'renamed', 'added', 'modified'])
        self.assertIsNone(changes[0]['note_id'])
        self.assertTrue(changes[1]['note_id'])
        self.assertNotIn('author', changes[0])
        self.assertEqual(changes[0]['commit'], self.git('rev-parse', 'HEAD').decode().strip())

    def test_bulk_moves_are_not_reported_as_content_modifications(self):
        outside = self.vault / 'old'
        outside.mkdir()
        for name in ('First', 'Second'):
            (outside / (name + '.md')).write_text(name + ' unique original\n')
        self.commit('Old layout')
        for note in outside.glob('*.md'):
            note.rename(self.shared / note.name)
        self.commit('Move shared directory')
        changes = self.build()['recent_changes']
        self.assertEqual(changes[0]['type'], 'renamed')
        self.assertEqual(changes[0]['title'], '目录迁移（2 篇笔记）')
        self.assertIsNone(changes[0]['note_id'])

    def test_missing_shared_root_and_cloud_placeholders_fail_closed(self):
        placeholder = self.shared / '.pending.md.icloud'
        placeholder.touch()
        with self.assertRaises(ValueError):
            collect_private_sources(self.notes, self.vault, self.config)
        placeholder.unlink()
        self.config['private_space']['source_dir'] = 'missing-shared'
        with self.assertRaises(ValueError):
            collect_private_sources(self.notes, self.vault, self.config)

    def test_reference_and_symlink_cannot_read_other_vault_content(self):
        outside = self.vault / 'personal'
        outside.mkdir()
        (outside / 'not-shared.md').write_text('UNSHARED_CANARY')
        (outside / 'image.png').write_bytes(b'UNSHARED_IMAGE_CANARY')
        for text in ('![[personal/not-shared]]', '![[not-shared]]',
                     '![outside](../../../../personal/image.png)'):
            self.note.write_text(text)
            with self.subTest(text=text), self.assertRaises(PrivateBundleError):
                self.build()
        self.note.write_text('Safe note')
        link = self.shared / 'escape'
        link.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ValueError):
            collect_private_sources(self.notes, self.vault, self.config)

    def test_referenced_image_in_shared_folder_is_encrypted(self):
        image = self.note.parent / 'attachments/pixel.png'
        image.write_bytes(b'FIXTURE_PRIVATE_IMAGE')
        self.note.write_text('![figure](attachments/pixel.png)\n')
        payload = self.build()
        self.assertEqual(len(payload['assets']), 1)
        self.assertIn('private-asset:', ''.join(n['html'] for f in payload['folders'] for n in f['notes']))

    def test_cleanup_preserves_public_body_and_purges_old_metadata_and_asset_copies(self):
        private = self.shared / 'path/attachments'
        private.mkdir()
        (private / 'data.txt').write_text('PRIVATE_ASSET_CANARY')
        self.config['_private_asset_paths'] = set()
        public = self.root / 'content/AI/Public.md'
        public.parent.mkdir(parents=True)
        public.write_text('HISTORICAL_EDITORIAL_BODY')
        leaked = self.root / 'static/images/unrelated/copy.txt'
        leaked.parent.mkdir(parents=True)
        leaked.write_text('PRIVATE_ASSET_CANARY')
        previous = Path.cwd()
        try:
            os.chdir(self.root)
            for name in ('.hash_cache.json', '.deepseek_cache.json', '.file_times.json'):
                Path(name).write_text(json.dumps({'personal/old.md': 'private', 'shared/path/x.md': 'private',
                                                 'coding/old.md': 'private', 'AI/Public.md': 'keep'}))
            clean_public_outputs(self.config)
            for name in ('.hash_cache.json', '.deepseek_cache.json', '.file_times.json'):
                self.assertEqual(json.loads(Path(name).read_text()), {'AI/Public.md': 'keep'})
        finally:
            os.chdir(previous)
        self.assertFalse(leaked.exists())
        self.assertEqual(public.read_text(), 'HISTORICAL_EDITORIAL_BODY')


class RawIncrementalTests(unittest.TestCase):
    def test_raw_default_ignores_matching_ai_response_and_explicit_ai_still_works(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'note.md'
            source.write_text('Current literal words.\n')
            cfg = {'output': {'content_dir': str(root / 'out')}, 'processing': {'deepseek_enabled': False}}
            key = processor.compute_deepseek_cache_key(source.read_text(), cfg)
            api = Mock(return_value='Explicit AI response.\n')
            with patch('modules.content_processor._compute_dates', return_value=('2026-01-01', '2026-01-01')):
                processor.process_single_note(str(source), 'note.md', str(root), cfg, api,
                    {'note.md': {'key': key, 'response': 'Previously rewritten AI words.\n'}})
                self.assertIn('Current literal words.', (root / 'out/note.md').read_text())
                self.assertNotIn('Previously rewritten', (root / 'out/note.md').read_text())
                api.assert_not_called()
                cfg['_without_deepseek'] = False
                processor.process_single_note(str(source), 'note.md', str(root), cfg, api, {})
                api.assert_called_once()
                self.assertIn('Explicit AI response.', (root / 'out/note.md').read_text())

    def test_changed_raw_publishing_does_not_reuse_ai_and_second_run_is_noop(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'source'
            source.mkdir()
            (source / 'new.md').write_text('Current raw wording\n')
            (source / 'historical.md').write_text('Old raw wording\n')
            output = root / 'content'
            output.mkdir()
            (output / 'historical.md').write_text('---\ntitle: Historical\n---\nHISTORICAL AI WORDING\n')
            hashes = root / 'hash.json'
            hashes.write_text(json.dumps({'historical.md': processor.compute_processing_hash(source / 'historical.md') + ':without-deepseek'}))
            cfg = {'output': {'content_dir': str(output)}, 'processing': {
                'deepseek_enabled': False, 'deepseek_cache_file': str(root / 'ai.json')}}
            api = Mock(side_effect=AssertionError('No API calls permitted'))
            with patch('modules.content_processor._generate_file_times_cache'), \
                 patch('modules.content_processor._compute_dates', return_value=('2026-01-01', '2026-01-01')):
                processor.process_all_notes(str(source), cfg, api, str(hashes))
                self.assertIn('HISTORICAL AI WORDING', (output / 'historical.md').read_text())
                self.assertIn('Current raw wording', (output / 'new.md').read_text())
                self.assertEqual(processor.get_files_to_process(str(source), str(hashes), cfg), ([], []))
                with patch('modules.content_processor.process_single_note') as process:
                    processor.process_all_notes(str(source), cfg, api, str(hashes))
                    process.assert_not_called()
            api.assert_not_called()


if __name__ == '__main__':
    unittest.main()
