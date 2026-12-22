# Hermes Voice Bridge

People speak to Hermes through networked speakers. The voice and the agent represent one assistant.

## Language

**Voice**:
The conversational voice of the **Agent**, with no independent identity or long-term memory.
_Avoid_: Second assistant

**Agent**:
Hermes, the authority for personal context, remembered information and tool use.
_Avoid_: Voice model

**Delegation**:
A request from the **Voice** to the **Agent** for information or an action on the user's behalf.
_Avoid_: Switching assistants

**Approval**:
Permission to proceed with a specific request under the **Agent**'s policy.
_Avoid_: Voice match

**Live voice connection**:
A period of two-way audio between a room device and the **Voice**.
_Avoid_: Conversation

**Room conversation**:
A thread with the **Agent** that a room resumes by default across **Live voice connections**. It does not imply a separate identity or separate **Long-term memory**.
_Avoid_: Private conversation

**Handoff**:
An explicitly requested move of a **Room conversation** to another room without copying it or merging the two rooms' histories.
_Avoid_: Device activation

**Background conversation**:
A displaced thread that remains available in its room for an explicit return until its own inactivity window expires.
_Avoid_: Background task

**Long-term memory**:
Information the **Agent** retains for recall across conversations, distinct from the current conversation's transcript.
_Avoid_: Chat history

## Optional speaker recognition and guest access

**Speaker recognition**:
An estimate of whose voice was heard, based on a comparison with enrolled voices. A match does not establish that the person is present or has permission to use the **Agent**.
_Avoid_: Authentication

**Household member**:
A person enrolled and authorised to use the **Agent** by voice.
_Avoid_: Any recognised voice

**Guest access**:
The limited access available when the person speaking is unknown, uncertain or not authorised. It excludes **Delegation** and access to household conversations, memory and tools.
_Avoid_: A shared household session
