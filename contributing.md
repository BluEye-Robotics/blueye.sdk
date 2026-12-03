# Contributing to blueye.sdk

## Before you open a pull request
`blueye.sdk` controls real hardware, and most of what it does can only be verified against a drone. For that reason we have two requirements for contributions.

### You need access to a Blueye drone
We only accept code contributions from people who can test their change on a Blueye drone. A passing test suite without a drone connected is not enough, since the tests that exercise the actual communication with the drone are skipped in that case.

In the pull request, state which drone model and Blunux version you tested on, and what you did to verify the change.

### Open an issue first
If there is something you want to contribute, open an [issue](https://github.com/BluEye-Robotics/blueye.sdk/issues) describing the problem or the feature and ask whether we want a pull request for it. Wait for a maintainer to answer before you start on the code. This saves you from spending time on something we can't merge, and lets us agree on the approach up front.

Pull requests that don't have an agreed-upon issue, or that haven't been tested on a drone, will be closed without review.

### One open pull request at a time
The repository limits external contributors to one open pull request at a time. If you are working on several agreed-upon issues and need more than one open, ask in the issue and we can lift the limit for you.

Don't have a drone? Bug reports, questions, and feature requests are still very welcome as issues.

## Project structure and context
`blueye.sdk` is a Python package that exposes the functionality of the Blueye app.
The SDK depends on three projects:

* [`ProtocolDefinitons`](https://github.com/BluEye-Robotics/ProtocolDefinitions) : This repository contains the definitions for the Protobuf messages used to communicate with the drone.
* [`blueye.protocol`](https://github.com/BluEye-Robotics/blueye.protocol) : This is the generated python package from the definitions in `ProtocolDefinitions`.
* [`blueye.sdk`](https://github.com/BluEye-Robotics/blueye.sdk) : Defines [ZeroMQ](https://zeromq.org/) sockets for telemetry-, control-, and request-response messages. These sockets are then wrapped into an easy to use Python object. `blueye.sdk` also adds functionality for downloading log files from the drone.

## Tests
To run the tests when connected to a surface unit with an active drone, do:

```shell
uv run pytest
```

To run tests when not connected to a drone, do:

``` shell
uv run pytest -k "not connected_to_drone"
```

## Documentation
The documentation is written in markdown and converted to html with [mkdocs](https://www.mkdocs.org/). To generate and open the documentation locally run

``` shell
uv run mkdocs serve
```

## Formatting
To keep the code style consistent [`Black`](https://pypi.org/project/black/) is used for code formatting.
To format code with black run `black .` in the project root directory.
Adding a pre-commit hook ensures black is run before every commit

```shell
uv tool install pre-commit --with pre-commit-uv --force-reinstall
pre-commit install
```

## Can't find what you are looking for?
We're continuously improving this project and if you feel features are missing or something feels clunky, please open an [issue](https://github.com/BluEye-Robotics/blueye.sdk/issues) and suggest a change.
