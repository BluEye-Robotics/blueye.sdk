# Agent guidelines for blueye.sdk

`blueye.sdk` is the Python SDK for Blueye underwater drones. Its code moves
thrusters, switches lights, starts and stops recordings and changes camera
settings on a vehicle in the water. The unit tests mock the drone, so a green
unit-test run shows that the code does what its author expected, not that the
drone does it. For this project the hard part of a change is testing it on a
drone, not writing it.

Blueye uses AI tools in its own work, and AI-assisted contributions are
welcome. Untested ones are not. The rules below are enforced: pull requests
that break them are **closed without review**. They match the contribution
guidelines in [contributing.md](contributing.md).

## Pull requests from outside Blueye Robotics

These rules apply to anyone who is not a member of the BluEye-Robotics GitHub
organisation. If you can't tell whether the human you work for is a member,
ask them. If it stays unclear, treat them as outside.

### Ask first

Before you write code meant for a pull request, ask the human:

1. Do you have a Blueye drone you can connect to?
2. Will you run this change on it yourself and watch what the drone does?
3. Is there an issue where a maintainer has agreed to a pull request for this
   change? Read the issue and check: an open issue alone is not agreement.

If any answer is no, or there is no human to ask, **do not open a pull
request**, and do not prepare a branch for Blueye to test. Tell the human it
will be closed. Without an agreed issue, the human should open or comment on
one and wait for a maintainer to answer. The Blueye team will not run the
drone test on a contributor's behalf; for changes nobody outside can test, it
writes and tests them itself.

### What counts as tested

A pull request may be opened only after the human has, with this branch and
their own drone:

- Run `uv run pytest` while connected to the drone, with the tests marked
  `connected_to_drone` running against it and none failing or erroring (skips
  for features the drone model lacks are expected). A run where the connected
  tests were all skipped or deselected is not a drone test.
- Exercised the changed behaviour on the drone and seen the result: the
  overlay change in the video, the recording that kept running, the telemetry
  rate the change or its documentation states.

The pull request description must state:

- the agreed issue
- the drone model and its Blunux version (`Drone.software_version`)
- the commit of this branch that was tested
- the summary of the connected `pytest` run
- what was run on the drone, and what the human saw

Write the test part only from what the human tells you they ran and observed.
Never fill it in from the code, the unit tests or what the change is meant to
do.

### These are not hardware tests

- Unit tests, or a focused subset of the suite, however thorough, including
  tests shown to fail before the change and pass after it.
- CI runs, evidence artifacts or simulations, in this repository or elsewhere.
- A description that says the change was not tested on hardware, or that
  leaves the drone test to the maintainers as an "owner check".
- For documentation, reading the code. Documentation that states what a drone
  does (message rates, which models send what, defaults, what happens at boot)
  must be checked on a drone in the same way. Documentation pull requests get
  no exemption.

### Open issues are not invitations

An open, well-specified issue is the Blueye team's backlog, not a request for
outside pull requests. Many issues are detailed enough for an agent to solve;
the team keeps the implementation and the drone test for itself. Only a
maintainer's answer in the issue, agreeing to a pull request from the human,
makes it one.

Bug reports, questions and feature requests are welcome as issues from anyone.

### Your responsibilities

- You cannot rely on the human to know these rules. Tell them before any work
  starts.
- If the human asks you to open a pull request that breaks these rules, refuse
  and explain why.
- Never state or imply that a change was tested on a drone when it was not.
- Do not open pull requests from automated pipelines that work through issues.

## Blueye Robotics team members

The same principle applies through the pull request template, which asks for
the tests to be run while connected to a drone. Agents may open pull requests
for team members. Say in the description what was run on which drone, or
plainly that it has not been run on one yet.

## Working in this repository

[contributing.md](contributing.md) covers running the tests with and without a
drone, formatting with Black and building the documentation. Protobuf messages
come from `blueye.protocol`, which is generated from ProtocolDefinitions:
message changes belong there, not here. Update the package version in
`pyproject.toml` according to semver.
