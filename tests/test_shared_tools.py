"""New tool journeys and isolation boundaries, without paid model calls."""
import asyncio
import json
import base64
from dataclasses import replace
import hashlib
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import ANY, patch, AsyncMock

from boring_pirates.common import assignment
from boring_pirates.common.history import FileHistory
from boring_pirates.common.ipc import settings
from boring_pirates.common.runtime import ToolRuntime
from boring_worker_kit.services import Services
from boring_worker_kit.file_policy import FilePolicy
from boring_worker_kit.execution import EnvironmentExecutor
from boring_worker_kit.host_limits import HostLimits
from boring_worker_kit.settings import EnvironmentSettings
from boring_worker_kit.task_client import ContainmentError
from boring_worker_kit.services import ServiceFailure
from boring_worker_kit.files import FileTools
from test_pirates import make_site, unit_environment, Script, tool_call, answer, records, UID

class ToolCase(unittest.IsolatedAsyncioTestCase):
    """Set-up and helpers for the tool tests; no tests of its own."""
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = settings(make_site(self.root, profiles={'alpha': {'active': True, 'model': 'synthetic',
            'allowed_tools': ['file_read', 'file_write', 'file_patch', 'file_read_bytes', 'file_write_bytes',
                              'file_list', 'file_search', 'exec', 'service_list', 'service_describe', 'service_call'],
            'allowed_services': ['canvas']}}), environment=unit_environment(self.root))
        self.spec = self.config.profiles['alpha']
        self.job = 'a'*32


    async def run_script(self, script, runtime=None, timeout=5, spec=None):
        history = FileHistory(self.config.history_dir, self.job, 'alpha', UID, 'mistral', 'synthetic')
        try:
            return await assignment.run(script, self.config.checkout, (spec or self.spec).resolve(),
                                        history, 'Goal/input/output/acceptance, or ordinary text.', timeout, runtime)
        finally:
            history.close()


    def trail(self):
        return records(self.config.history_dir/(self.job+'.jsonl'))


    def executor(self):
        # Explicit injected development fixture only: production has no local fallback.
        config = EnvironmentSettings('parrot', self.config.checkout, (self.config.checkout,), None,
                                     'boring-pirate-task-parrot', Path('/system.slice/system-pirateparrot.slice'), 1024)
        return EnvironmentExecutor(config, HostLimits(task_slots=2, job_timeout_seconds=30))


class SharedToolTest(ToolCase):
    async def test_file_format_parity_strict_admission_and_bytes(self):
        original = b'\xff\xfe' + 'first\r\nsecond\r\n'.encode('utf-16-le')
        (self.config.checkout/'note').write_bytes(original)
        result = await self.run_script(Script(
            tool_call('1', 'file_read', root='work', path='note'),
            tool_call('2', 'file_patch', root='work', path='note', expected_sha256=hashlib.sha256(original).hexdigest(),
                      edits=[{'old_text': 'first', 'new_text': 'new'}]),
            tool_call('3', 'file_write_bytes', root='work', path='raw', data=base64.b64encode(b'\x00\xff').decode(), expected_sha256=None),
            tool_call('4', 'file_read_bytes', root='work', path='raw'),
            tool_call('5', 'file_write', root='work', path='bad', content='no', expected_sha256=None, operation='file_read'),
            answer('done')))
        self.assertEqual((result['state'], result['write_actions_count'], result['tool_errors_count']), ('completed', 2, 1))
        self.assertEqual((self.config.checkout/'note').read_bytes(), b'\xff\xfe'+'new\r\nsecond\r\n'.encode('utf-16-le'))
        self.assertEqual((self.config.checkout/'raw').read_bytes(), b'\x00\xff')
        self.assertFalse((self.config.checkout/'bad').exists())
        self.assertEqual(result['tool_errors'][0]['tool'], 'file_write')

    async def test_disallowed_dispatch_and_readonly_root(self):
        readonly = self.root/'facts'; readonly.mkdir(); (readonly/'doc').write_text('fact')
        policy = FilePolicy.parse({'roots': {'facts': {'path': str(readonly), 'read': True, 'write': False}}})
        spec = replace(self.spec, tools=frozenset({'file_read','file_write'}), files=policy)
        result = await self.run_script(Script(
            tool_call('1', 'exec', command='touch wrong'),
            tool_call('2', 'file_write', root='facts', path='bad', content='x', expected_sha256=None),
            tool_call('3', 'file_read', root='facts', path='doc'), answer('done')), spec=spec)
        self.assertEqual(result['tool_errors_count'], 2)
        self.assertFalse((readonly/'bad').exists())
        self.assertEqual(self.trail()[-3]['data']['value']['content'], 'fact')
        self.assertFalse((self.config.checkout/'wrong').exists())  # the refused exec ran nothing
        self.assertEqual(sorted(p.name for p in readonly.iterdir()), ['doc'])
        self.assertEqual((readonly/'doc').read_text(), 'fact')

    async def test_exec_real_uid_nonzero_and_bounded_output(self):
        runtime = ToolRuntime(executor=self.executor())
        result = await self.run_script(Script(
            tool_call('1', 'exec', command="touch made; id -u; python3 -c 'print(\"x\"*10000)'; exit 7", timeout_seconds=10),  # room for a loaded host
            answer('nonzero reported')), runtime)
        outcome = next(x['data'] for x in self.trail() if x['kind']=='tool_result')
        self.assertTrue(outcome['ok'])
        self.assertEqual(outcome['value']['exit_code'], 7)
        self.assertTrue(outcome['value']['stdout_truncated'])
        self.assertTrue(outcome['value']['stdout'].startswith(str(UID)))
        self.assertEqual(result['tool_errors_count'], 0)
        self.assertTrue((self.config.checkout/'made').is_file())  # it really ran, in the checkout

    async def test_file_write_settles_and_receipt_survives_disconnect(self):
        entered, release = threading.Event(), threading.Event()
        original = FileTools._call
        def slow(owner, name, request):
            entered.set(); release.wait(2)
            return original(owner, name, request)
        with patch.object(FileTools, '_call', slow):
            work = asyncio.create_task(self.run_script(Script(tool_call('1', 'file_write', root='work',
                path='settled', content='yes', expected_sha256=None))))
            self.assertTrue(await asyncio.to_thread(entered.wait, 1))
            work.cancel(); await asyncio.sleep(.02); self.assertFalse(work.done()); release.set()
            with self.assertRaises(asyncio.CancelledError): await work
        self.assertEqual((self.config.checkout/'settled').read_text(), 'yes')
        receipt = next(x['data'] for x in self.trail() if x['kind']=='tool_result')
        self.assertTrue(receipt['settled_after_cancellation'])
        self.assertEqual(self.trail()[-1]['data']['write_actions_count'], 1)

    async def test_exec_cancellation_keeps_sibling_alive(self):
        executor = self.executor()
        # Its own timeout is far off, so only the cancellation can end it within the poll below.
        slow = asyncio.create_task(executor.execute('echo $$ > pid; exec sleep 10', None, 20))
        sibling = asyncio.create_task(executor.execute('sleep .1; printf sibling', None, 10))
        pid_file = self.config.checkout/'pid'
        for _ in range(500):  # up to 5 s on a loaded host
            if pid_file.exists() and pid_file.read_text().strip():
                break
            await asyncio.sleep(.01)
        pid = int(pid_file.read_text())
        self.assertTrue(Path(f'/proc/{pid}').exists())
        slow.cancel()
        with self.assertRaises(asyncio.CancelledError): await slow
        self.assertEqual((await sibling)['stdout'], 'sibling')
        for _ in range(500):  # the cancelled command is gone (killed and reaped), not left running
            if not Path(f'/proc/{pid}').exists():
                break
            await asyncio.sleep(.01)
        self.assertFalse(Path(f'/proc/{pid}').exists())

    async def test_cleanup_uncertainty_is_fatal(self):
        executor = AsyncMock()
        executor.execute.side_effect = ContainmentError('cleanup not confirmed')
        with self.assertRaises(ContainmentError):
            await self.run_script(Script(tool_call('1', 'exec', command='anything')), ToolRuntime(executor=executor))
        self.assertEqual(self.trail()[-1]['data']['state'], 'failed')

    async def test_service_narrowing_identity_and_failure_evidence(self):
        authority = AsyncMock()
        authority.request.side_effect = [
            {'caller':'pirate/parrot', 'services':[{'name':'canvas'}, {'name':'private'}]},
            {'caller':'pirate/parrot','token':'parrot-token','grant':{'name':'canvas','url':'https://canvas.test/mcp'}},
            {'caller':'pirate/other','token':'other-token','grant':{'name':'canvas','url':'https://canvas.test/mcp'}}]
        runtime = ToolRuntime(authority=authority)
        self.assertIsNone(runtime.services)  # the caller is known with the first token
        self.addAsyncCleanup(runtime.close)
        call = AsyncMock(side_effect=ServiceFailure({'status':'failed','code':'tool_error','effects':'unknown','message':'lost'}))
        with patch.object(Services, 'call', call):
            result = await self.run_script(Script(
                tool_call('1','service_list'),
                tool_call('2','service_call',service='private',tool='write',arguments={}),
                tool_call('3','service_call',service='canvas',tool='write',arguments={'text':'x'}),
                tool_call('4','service_call',service='canvas',tool='write',arguments={'text':'y'}),
                answer('unknown effects')), runtime)
        self.assertEqual(authority.request.await_count, 3)
        call.assert_awaited_once_with('canvas', 'write', {'text':'x'}, 'parrot-token', grant={'name':'canvas','url':'https://canvas.test/mcp'},
                                     timeout=ANY)
        self.assertLessEqual(call.await_args.kwargs['timeout'], 30)  # the service contract caps the time left
        self.assertEqual(runtime.services.pond, 'pirate/parrot')  # set once; another caller is a failure
        outcomes=[x['data'] for x in self.trail() if x['kind']=='tool_result']
        self.assertEqual([x['name'] for x in outcomes[0]['value']['services']], ['canvas'])
        self.assertEqual(outcomes[1]['refusal']['status'], 'refused')
        self.assertEqual(outcomes[2]['failure']['effects'], 'unknown')
        self.assertEqual(outcomes[3]['failure']['message'],
                         "RuntimeError: The Pirate failed; see its log for details.")
        self.assertNotIn("caller 'pirate/other'", json.dumps(result))
        self.assertEqual(result['tool_errors_count'], 3)

    async def test_service_call_takes_file_references_and_save_to(self):
        (self.config.checkout / 'note.txt').write_bytes(b'line one\r\nline two\n')
        grant = {'caller': 'pirate/parrot', 'token': 'parrot-token',
                 'grant': {'name': 'canvas', 'url': 'https://canvas.test/mcp'}}
        authority = AsyncMock()
        authority.request.side_effect = [dict(grant), dict(grant), dict(grant)]
        runtime = ToolRuntime(authority=authority)
        self.addAsyncCleanup(runtime.close)
        call = AsyncMock(return_value={'content': [{'type': 'text', 'text': 'drawn'}]})
        root = 'work'  # the checkout
        reference = {'$file': {'root': root, 'path': 'note.txt'}}
        with patch.object(Services, 'call', call):
            result = await self.run_script(Script(
                tool_call('1', 'service_call', service='canvas', tool='write', arguments={'text': reference}),
                tool_call('2', 'service_call', service='canvas', tool='write', arguments={'text': 'y'},
                          save_to={'root': root, 'path': 'answer.txt', 'expected_sha256': None}),
                tool_call('3', 'service_call', service='canvas', tool='write', arguments={},
                          save_to={'root': root, 'path': 'missing-dir/answer.txt', 'expected_sha256': None}),
                tool_call('4', 'service_call', service='canvas', tool='write', arguments={},
                          save_to={'root': root, 'path': 'x'}),
                answer('done')), runtime, timeout=30)  # save_to keeps 5 s of the assignment back
        # The service saw the file's exact text (line ends kept), never the reference.
        self.assertEqual(call.await_args_list[0].args[2], {'text': 'line one\r\nline two\n'})
        self.assertEqual((self.config.checkout / 'answer.txt').read_text(), 'drawn')
        self.assertEqual(call.await_count, 2)  # missing directory and malformed save_to: refused before the call
        self.assertEqual(authority.request.await_count, 2)  # a token only right before a call is sent
        outcomes = [x['data'] for x in self.trail() if x['kind'] == 'tool_result']
        self.assertEqual(outcomes[1]['value']['saved_to']['path'], 'answer.txt')
        self.assertEqual([outcomes[2]['refusal']['status'], outcomes[3]['refusal']['status']], ['refused', 'refused'])
        self.assertEqual(result['tool_errors_count'], 2)
        # The saved answer counts as a write: write actions, reminders and the FILES check see it.
        self.assertEqual([w['path'] for w in result['write_actions']], ['answer.txt'])

    async def test_a_failed_save_is_a_failed_observation_and_stops_the_turn(self):
        # Review finding F1: the service answered but the save did not land (disk full). The model
        # sees the answer and a failure; a later call of the same turn, which may rely on
        # the file, does not run.
        from test_pirates import Turn
        real = FileTools._file_call

        def full(tools, operation, request):
            if operation == 'file_write' and request.get('path') == 'answer.json':
                raise OSError(28, 'No space left on device')
            return real(tools, operation, request)
        authority = AsyncMock()
        authority.request.return_value = {'caller': 'pirate/parrot', 'token': 't',
                                          'grant': {'name': 'canvas', 'url': 'https://canvas.test/mcp'}}
        runtime = ToolRuntime(authority=authority)
        self.addAsyncCleanup(runtime.close)
        call = AsyncMock(return_value={'content': [{'type': 'text', 'text': 'drawn'}]})
        calls = [{'id': '1', 'name': 'service_call', 'arguments': {
                     'service': 'canvas', 'tool': 'w', 'arguments': {},
                     'save_to': {'root': 'work', 'path': 'answer.json', 'expected_sha256': None}}},
                 {'id': '2', 'name': 'file_write', 'arguments': {
                     'root': 'work', 'path': 'after.txt', 'content': 'x', 'expected_sha256': None}}]
        with patch.object(Services, 'call', call), patch.object(FileTools, '_file_call', full):
            result = await self.run_script(Script(
                Turn({'role': 'assistant', 'content': None}, calls, '', 'tool_calls', {}, 'm'),
                answer('done')), runtime, timeout=30)
        outcomes = [x['data'] for x in self.trail() if x['kind'] == 'tool_result']
        first, second = outcomes
        self.assertFalse(first['ok'])
        self.assertEqual((first['failure']['code'], first['failure']['effects']), ('save_to_failed', 'unknown'))
        self.assertEqual(first['value']['content'], [{'type': 'text', 'text': 'drawn'}])  # the answer is kept
        self.assertEqual(second['status'], 'not_started')
        self.assertFalse((self.config.checkout / 'after.txt').exists())
        self.assertEqual(call.await_count, 1)
        self.assertEqual(result['write_actions_count'], 0)
        self.assertEqual(result['tool_errors_count'], 1)

    async def test_a_save_that_lands_at_the_timeout_still_counts_as_a_write(self):
        # The assignment times out while the save is writing: the write is waited for, so
        # write_actions and the transcript have it before the Pirate answers.
        import threading
        from boring_worker_kit import file_refs
        from boring_worker_kit.files import FileTools
        release, real = threading.Event(), FileTools._file_call

        def slow_write(tools, operation, request):
            if operation == 'file_write' and request.get('path') == 'late.txt':
                release.wait(3)
            return real(tools, operation, request)
        authority = AsyncMock()
        authority.request.return_value = {'caller': 'pirate/parrot', 'token': 't',
                                          'grant': {'name': 'canvas', 'url': 'https://canvas.test/mcp'}}
        runtime = ToolRuntime(authority=authority)
        self.addAsyncCleanup(runtime.close)

        async def answer_slowly(*args, **kwargs):
            await asyncio.sleep(0.85)  # little time left for the save, which then stalls past the deadline
            return {'content': [{'type': 'text', 'text': 'late'}]}
        threading.Timer(2.0, release.set).start()
        with patch.object(Services, 'call', answer_slowly), patch.object(FileTools, '_file_call', slow_write), \
                patch.object(file_refs, 'REPLY_MARGIN_SECONDS', 0.1), patch.object(file_refs, 'SAVE_FLOOR_SECONDS', 0.0):
            result = await self.run_script(Script(
                tool_call('1', 'service_call', service='canvas', tool='w', arguments={},
                          save_to={'root': 'work', 'path': 'late.txt', 'expected_sha256': None}),
                answer('never')), runtime, timeout=1)
        self.assertEqual(result['state'], 'timed_out')
        self.assertEqual([w['path'] for w in result['write_actions']], ['late.txt'])
        self.assertEqual((self.config.checkout / 'late.txt').read_text(), 'late')
        late = [x['data'] for x in self.trail() if x['kind'] == 'tool_result']
        self.assertTrue(late[-1]['settled_after_cancellation'])

    async def test_save_to_and_file_references_need_the_flavours_file_tools(self):
        (self.config.checkout / 'note.txt').write_text('x')
        authority = AsyncMock()
        authority.request.return_value = {'caller': 'pirate/parrot', 'token': 't',
                                          'grant': {'name': 'canvas', 'url': 'https://canvas.test/mcp'}}
        runtime = ToolRuntime(authority=authority)
        self.addAsyncCleanup(runtime.close)
        call = AsyncMock(return_value={'content': []})
        spec = replace(self.spec, tools=frozenset({'service_call'}))
        with patch.object(Services, 'call', call):
            await self.run_script(Script(
                tool_call('1', 'service_call', service='canvas', tool='w', arguments={'a': [{'$file': {'root': 'work', 'path': 'note.txt'}}]}),
                tool_call('2', 'service_call', service='canvas', tool='w', arguments={},
                          save_to={'root': 'work', 'path': 'o.txt', 'expected_sha256': None}),
                answer('done')), runtime, spec=spec, timeout=30)
        outcomes = [x['data'] for x in self.trail() if x['kind'] == 'tool_result']
        self.assertEqual([o['refusal']['code'] for o in outcomes], ['forbidden', 'forbidden'])
        call.assert_not_awaited()
        authority.request.assert_not_awaited()  # refused before any token
        self.assertFalse((self.config.checkout / 'o.txt').exists())


    async def test_screenshot_png_save_obeys_binary_write_grant(self):
        authority = AsyncMock()
        authority.request.return_value = {'caller': 'pirate/parrot', 'token': 't',
                                          'grant': {'name': 'canvas', 'url': 'https://canvas.test/mcp'}}
        runtime = ToolRuntime(authority=authority)
        self.addAsyncCleanup(runtime.close)
        image = png(3, 2)
        reply = {'mime_type': 'image/png', 'bytes': len(image), 'sha256': hashlib.sha256(image).hexdigest(),
                 'data': base64.b64encode(image).decode()}
        service = AsyncMock(return_value={'content': [{'type': 'text', 'text': json.dumps(reply)}]})
        shot = tool_call('1', 'service_call', service='canvas', tool='web_screenshot', arguments={'inline': True},
                         save_to={'root': 'work', 'path': 'shot.png', 'expected_sha256': None, 'format': 'png'})
        denied = replace(self.spec, tools=frozenset({'service_call', 'file_write'}))
        allowed = replace(self.spec, tools=frozenset({'service_call', 'file_write_bytes'}))
        with patch.object(Services, 'call', service):
            result = await self.run_script(Script(shot, answer('done')), runtime, spec=denied, timeout=30)
            refused = next(row['data'] for row in self.trail() if row['kind'] == 'tool_result')
            self.assertEqual(refused['refusal']['code'], 'forbidden')
            authority.request.assert_not_awaited()
            service.assert_not_awaited()
            self.assertFalse((self.config.checkout / 'shot.png').exists())
            self.job = 'b' * 32
            result = await self.run_script(Script(shot, answer('done')), runtime, spec=allowed, timeout=30)
        self.assertEqual((result['tool_errors_count'], result['write_actions_count']), (0, 1))
        self.assertEqual((self.config.checkout / 'shot.png').read_bytes(), image)
        self.assertNotIn(reply['data'], json.dumps(self.trail()))


def png(width, height):
    import struct, zlib
    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))
    raw = b''.join(b'\x00' + b'\x00\x00\x00' * width for _ in range(height))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(raw)) + chunk(b'IEND', b''))


class ViewImageTest(ToolCase):
    async def test_the_model_sees_the_latest_image_only(self):
        (self.config.checkout / 'one.png').write_bytes(png(3, 2))
        (self.config.checkout / 'two.png').write_bytes(png(5, 4))
        (self.config.checkout / 'pic.svg').write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')
        seen = []

        class Watching(Script):
            async def complete(self, messages):
                seen.append([dict(m) for m in messages])
                return await super().complete(messages)
        spec = replace(self.spec, tools=self.spec.tools | {'view_image'})
        result = await self.run_script(Watching(
            tool_call('1', 'view_image', root='work', path='one.png'),
            tool_call('2', 'view_image', root='work', path='pic.svg'),
            tool_call('3', 'view_image', root='work', path='two.png'),
            answer('looked')), spec=spec)
        self.assertEqual(result['state'], 'completed')
        after_first = seen[1][-1]
        self.assertEqual(after_first['role'], 'user')
        self.assertTrue(after_first['content'][1]['image_url'].startswith('data:image/png;base64,'))
        tool_result = next(m for m in seen[1] if m['role'] == 'tool')
        self.assertIn('"width": 3', tool_result['content'])  # metadata only, no image bytes in the text
        self.assertNotIn('base64', tool_result['content'])
        svg = [m for m in seen[2] if m['role'] == 'tool'][-1]
        self.assertIn('PNG or JPEG', svg['content'])
        final = seen[3]
        images = [p for m in final if isinstance(m.get('content'), list) for p in m['content'] if p['type'] == 'image_url']
        self.assertEqual(len(images), 1)  # the first image became a note
        self.assertIn('only the latest image', json.dumps(final))
        tool_records = [r['data'] for r in self.trail() if r['kind'] == 'tool_result']
        self.assertNotIn('base64,', json.dumps(tool_records))  # the transcript keeps no image bytes

    async def test_second_image_in_one_turn_refuses_before_read_and_success_receipt(self):
        (self.config.checkout / 'one.png').write_bytes(png(3, 2))
        (self.config.checkout / 'two.png').write_bytes(png(5, 4))
        seen = []
        class Watching(Script):
            async def complete(self, messages):
                seen.append([dict(m) for m in messages])
                return await super().complete(messages)
        first = tool_call('one', 'view_image', root='work', path='one.png')
        second = tool_call('two', 'view_image', root='work', path='two.png')
        turn = replace(first, calls=[*first.calls, *second.calls])
        from boring_pirates.common import assignment
        original = assignment.read_image
        with patch.object(assignment, 'read_image', wraps=original) as read:
            result = await self.run_script(Watching(turn, answer('looked')),
                                           spec=replace(self.spec, tools=self.spec.tools | {'view_image'}))
        self.assertEqual(result['state'], 'completed')
        self.assertEqual(read.await_count, 1)
        receipts = [r['data'] for r in self.trail() if r['kind'] == 'tool_result']
        self.assertTrue(receipts[0]['ok'])
        self.assertTrue(receipts[0]['value']['attached'])
        self.assertFalse(receipts[1]['ok'])
        self.assertEqual(receipts[1]['refusal']['code'], 'limit')
        self.assertNotIn('value', receipts[1])
        attached = [p for m in seen[1] if isinstance(m.get('content'), list)
                    for p in m['content'] if p['type'] == 'image_url']
        self.assertEqual(len(attached), 1)
        self.assertTrue(attached[0]['image_url'].endswith(base64.b64encode(png(3, 2)).decode('ascii')))

    async def test_not_offered_unless_configured_and_limits_hold(self):
        from boring_pirates.common import images
        (self.config.checkout / 'big.png').write_bytes(png(5000, 1))
        spec = replace(self.spec, tools=self.spec.tools | {'view_image'})
        result = await self.run_script(Script(
            tool_call('1', 'view_image', root='work', path='big.png'), answer('ok')), spec=spec)
        self.assertIn('4096', result['tool_errors'][0]['error'])
        self.job = 'b' * 32
        result = await self.run_script(Script(
            tool_call('1', 'view_image', root='work', path='big.png'), answer('ok')))
        self.assertIn('disabled by profile', result['tool_errors'][0]['error'])
        with self.assertRaises(Exception):
            images.dimensions(b'\xff\xd8\xff\xd9')
