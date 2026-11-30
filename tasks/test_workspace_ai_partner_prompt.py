import json

from .workspace_tools import AI_SYSTEM_PROMPT
from .ai_actions import action_instructions


def test_ai_system_prompt_contains_partner_language():
    assert 'co-business partner' in AI_SYSTEM_PROMPT.lower()
    assert 'advisor' in AI_SYSTEM_PROMPT.lower() or 'advise' in AI_SYSTEM_PROMPT.lower()
    assert 'approve' in AI_SYSTEM_PROMPT.lower() or 'approval' in AI_SYSTEM_PROMPT.lower()
    assert 'location' in AI_SYSTEM_PROMPT.lower()
    assert 'capacity' in AI_SYSTEM_PROMPT.lower() or 'team capacity' in AI_SYSTEM_PROMPT.lower()
    assert 'never claim an action has already happened' in AI_SYSTEM_PROMPT.lower() or (
        'never implement changes yourself' in AI_SYSTEM_PROMPT.lower()
    )


def test_action_instructions_contains_partner_language():
    snapshot = {
        'workspace': {'name': 'Test Workspace', 'location': 'Downtown'},
        'team_capacity': {'available_hours': 40, 'utilization': 0.75},
        'tasks': [{'title': 'Task 1', 'status': 'active'}],
        'struggles': ['Late deliveries', 'Low team morale'],
    }
    instructions = action_instructions(snapshot)

    assert 'co-business partner' in instructions.lower()
    assert 'approval' in instructions.lower() or 'approve' in instructions.lower()
    assert 'pending action format' in instructions.lower() or (
        'existing pending action format' in instructions.lower()
    )
    assert 'location' in instructions.lower()
    assert 'capacity' in instructions.lower() or 'team capacity' in instructions.lower()


def test_action_instructions_uses_pending_action_format():
    snapshot = {
        'workspace': {'name': 'Test Workspace', 'location': 'Downtown'},
        'team_capacity': {'available_hours': 40, 'utilization': 0.75},
        'tasks': [{'title': 'Task 1', 'status': 'active'}],
    }
    instructions = action_instructions(snapshot)

    assert '"answer"' in instructions
    assert '"actions"' in instructions
    assert 'action shape' in instructions.lower() or 'action format' in instructions.lower()


def test_action_instructions_emphasizes_owner_approval():
    snapshot = {
        'workspace': {'name': 'Test Workspace', 'location': 'Downtown'},
        'team_capacity': {'available_hours': 40, 'utilization': 0.75},
        'tasks': [{'title': 'Task 1', 'status': 'active'}],
    }
    instructions = action_instructions(snapshot)

    assert 'owner' in instructions.lower()
    assert 'approve' in instructions.lower() or 'approval' in instructions.lower()


def test_action_instructions_mentions_recent_history():
    snapshot = {
        'workspace': {'name': 'Test Workspace', 'location': 'Downtown'},
        'team_capacity': {'available_hours': 40, 'utilization': 0.75},
        'tasks': [{'title': 'Task 1', 'status': 'active'}],
        'struggles': ['Late deliveries'],
    }
    instructions = action_instructions(snapshot)

    assert 'history' in instructions.lower() or 'recent' in instructions.lower()
    assert 'struggles' in instructions.lower()
