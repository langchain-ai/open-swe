"""Direct API callers need the deployment's LangSmith API key; Slack's people are
identified by Slack.

Docs: https://docs.langchain.com/langsmith/python/managed-deep-agents-identity
"""

from managed_deepagents import auth, define_identity

identity = define_identity(auth=auth.langsmith_api_key())
