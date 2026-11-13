import unittest
from unittest.mock import Mock

from pydantic import BaseModel

from src.agents.tool_selection import select_mcp_tool_names
from src.agents.tools.slack_links import create_slack_link_tools, parse_slack_permalink
from src.agents.tools.tool_def import ToolDef


class ThreadArgs(BaseModel):
    channel_id: str
    message_ts: str
    limit: int = 20
    cursor: str | None = None


class SlackLinksTests(unittest.TestCase):
    def setUp(self):
        self.remote = Mock(return_value='Messages and next_cursor=next-page')
        self.reader = ToolDef(name='slack_read_thread', description='Read', args_schema=ThreadArgs,
                              func=self.remote, agent_roles=['core', 'auth_services'])
        self.tool = create_slack_link_tools([self.reader])[0]

    def test_message_permalink_reads_exact_timestamp_without_search(self):
        url = 'https://teamivy-workspace.slack.com/archives/C097CCATJS2/p1789557472026759'
        result = self.tool.invoke({'url': url})
        self.remote.assert_called_once_with(channel_id='C097CCATJS2', message_ts='1789557472.026759',
                                            limit=20, cursor=None)
        self.assertIn(url, result)
        self.assertIn('Linked message: 1789557472.026759', result)
        self.assertEqual(self.tool.agent_roles, self.reader.agent_roles)

    def test_reply_link_uses_parent_and_preserves_linked_reply_and_pagination(self):
        url = ('https://teamivy-workspace.slack.com/archives/C097CCATJS2/p1789557472026759'
               '?thread_ts=1788871990.928549&cid=C097CCATJS2')
        result = self.tool.invoke({'url': url, 'cursor': 'page-two', 'limit': 5})
        self.remote.assert_called_once_with(channel_id='C097CCATJS2', message_ts='1788871990.928549',
                                            limit=5, cursor='page-two')
        self.assertIn('Linked message: 1789557472.026759', result)
        self.assertIn('Thread: 1788871990.928549', result)
        self.assertIn('next_cursor=next-page', result)

    def test_invalid_links_never_reach_mcp_or_search(self):
        for url in ('https://slack.com.evil.example/archives/C1/p1789557472026759',
                    'https://user:secret@team.slack.com/archives/C1/p1789557472026759',
                    'http://team.slack.com/archives/C1/p1789557472026759',
                    'https://team.slack.com/archives/C1/p123',
                    'https://team.slack.com/archives/C1/p1789557472026759?thread_ts=bad',
                    'https://team.slack.com/archives/C1/p1789557472026759?thread_ts=1788871990.928549&thread_ts=bad'):
            with self.subTest(url=url):
                self.assertTrue(self.tool.invoke({'url': url}).startswith('Error:'))
        self.remote.assert_not_called()

    def test_direct_read_failures_keep_error_status_and_auth_fragment(self):
        error = 'Error: Authentication required https://example.org/auth#training-7'
        self.remote.return_value = error
        result = self.tool.invoke({'url': 'https://team.slack.com/archives/C1/p1789557472026759'})
        self.assertEqual(result, error)

    def test_link_reader_needs_a_compatible_discovered_thread_tool(self):
        self.assertEqual(create_slack_link_tools([]), [])
        self.assertEqual(parse_slack_permalink('https://team.slack.com/archives/G123/p1789557472000001')['thread_ts'],
                         '1789557472.000001')

    def test_initial_surface_keeps_navigation_and_defers_search(self):
        names = ['slack_read_link', 'slack_read_thread', 'slack_search_public']
        self.assertEqual(select_mcp_tool_names('Explain token validation', names),
                         {'slack_read_link'})
        selected = select_mcp_tool_names('Search Slack for the incident discussion', names)
        self.assertEqual(selected, {'slack_read_link'})


class AttachmentMetadataTests(unittest.TestCase):
    def test_detailed_metadata_and_file_ids_are_requested_when_supported(self):
        from typing import Literal

        class DetailedThread(ThreadArgs):
            response_format: Literal['concise', 'detailed'] = 'concise'
            include_files: bool = False

        remote = Mock(return_value='{"files":[{"id":"F123", "name":"network.har"}]}')
        reader = ToolDef(name='slack_read_thread', description='Read a thread', args_schema=DetailedThread,
                         func=remote, agent_roles=['core'])
        link = create_slack_link_tools([reader])[0]
        output = link.invoke({'url': 'https://team.slack.com/archives/C123/p1789557472026759'})
        self.assertEqual(remote.call_args.kwargs['response_format'], 'detailed')
        self.assertTrue(remote.call_args.kwargs['include_files'])
        self.assertIn('F123', output)
        self.assertIn('does not download attached files', link.description)

    def test_unsupported_detailed_format_is_not_invented(self):
        from typing import Literal

        class ConciseThread(ThreadArgs):
            response_format: Literal['concise'] = 'concise'

        remote = Mock(return_value='thread')
        reader = ToolDef(name='slack_read_thread', description='Read a thread', args_schema=ConciseThread,
                         func=remote, agent_roles=['core'])
        create_slack_link_tools([reader])[0].invoke({
            'url': 'https://team.slack.com/archives/C123/p1789557472026759',
        })
        self.assertEqual(remote.call_args.kwargs['response_format'], 'concise')
