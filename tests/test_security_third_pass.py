"""Third-pass adversarial regressions: never equate an existing happy path with a boundary proof."""
import os
import pytest
from metacog_agent.tools import Sandbox, ToolContext, ToolError, SandboxError, default_registry


def invoke(tmp_path, name, args, **sandbox_kwargs):
    return default_registry().invoke(name, args, ToolContext(Sandbox(tmp_path, **sandbox_kwargs)))


def test_grep_file_scope_does_not_scan_neighbor(tmp_path):
    (tmp_path / 'wanted.txt').write_text('wanted entry\n')
    (tmp_path / 'neighbor.txt').write_text('private_neighbor_canary\n')
    result = invoke(tmp_path, 'grep', {'path':'wanted.txt', 'pattern':'private_neighbor_canary'})
    assert result['matches'] == []


@pytest.mark.parametrize('expression', ['1e309', 'exp(1000)', '(2**64)**64'])
def test_calc_bounded_numeric_results(tmp_path, expression):
    with pytest.raises(ToolError):
        invoke(tmp_path, 'calc', {'expression': expression})


def test_stats_reject_nonfinite_aggregate(tmp_path):
    with pytest.raises(ToolError):
        invoke(tmp_path, 'stats_of', {'text': '1e308 1e308'})


def test_stats_refuses_partial_file_as_complete_sample(tmp_path):
    (tmp_path/'many.txt').write_text('1\n'*600_000)
    with pytest.raises(ToolError):
        invoke(tmp_path, 'stats_of', {'path':'many.txt'})


def test_recursive_delete_of_directory_is_disabled(tmp_path):
    nested = tmp_path/'nested'
    nested.mkdir()
    (nested/'keep.txt').write_text('must remain')
    with pytest.raises((ToolError, SandboxError)):
        invoke(tmp_path, 'remove_path', {'path':'nested'})
    assert (nested/'keep.txt').read_text() == 'must remain'


def test_delete_internal_symlink_cannot_delete_target(tmp_path):
    (tmp_path/'keep.txt').write_text('must remain')
    try:
        (tmp_path/'shortcut.txt').symlink_to(tmp_path/'keep.txt')
    except (OSError, NotImplementedError):
        pytest.skip('symlinks are not available')
    with pytest.raises((ToolError, SandboxError)):
        invoke(tmp_path,'remove_path', {'path':'shortcut.txt'})
    assert (tmp_path/'keep.txt').read_text() == 'must remain'


def test_explicit_network_flag_alone_does_not_allow_localhost(tmp_path):
    with pytest.raises((ToolError, SandboxError)):
        invoke(tmp_path,'fetch_text',{'url':'http://127.0.0.1:9/admin'},allow_network=True)


def test_http_origin_allowlist_is_literal_and_rejects_redirected_origin(tmp_path):
    with pytest.raises((ToolError, SandboxError, ValueError)):
        invoke(tmp_path,'fetch_text',{'url':'https://untrusted.example/data'},
               allow_network=True, allowed_http_hosts=('trusted.example',))


def test_invalid_http_allowlist_rejected_at_construction(tmp_path):
    for hosts in [('127.0.0.1',), ('localhost',), ('*.example.com',), ('https://example.com',), ('example.com:443',)]:
        with pytest.raises(ValueError):
            Sandbox(tmp_path, allow_network=True, allowed_http_hosts=hosts)
