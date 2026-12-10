import logging
import logging.handlers

import blueye.protocol as bp

from blueye.sdk import Drone
from blueye.sdk.mission import (
    create_camera_instruction,
    create_go_to_seabed_instruction,
    create_go_to_surface_instruction,
    prepare_new_mission,
)

# Set up logging
logger = logging.getLogger("blueye.sdk")
logger.setLevel(logging.DEBUG)
socket_handler = logging.handlers.SocketHandler(
    "localhost", logging.handlers.DEFAULT_TCP_LOGGING_PORT
)
logger.addHandler(socket_handler)

# Create some instructions for the mission
go_to_seabed = create_go_to_seabed_instruction()
take_picture = create_camera_instruction(bp.CameraAction.CAMERA_ACTION_TAKE_PHOTO)
go_to_surface = create_go_to_surface_instruction()

# Create a mission with the instructions
mission = prepare_new_mission(
    instruction_list=[go_to_seabed, take_picture, go_to_surface],
    mission_id=0,
    mission_name="Go to seabed and take a picture",
)

# Establish a connection to the drone
d = Drone(log_notifications=True)

# Send the mission to the drone and start it. This raises an exception that names the reason if
# the drone does not accept the mission or cannot start it.
d.mission.load_and_run(mission)

# Stay connected until the mission has ended. If the script exits, the SDK stops petting the
# drone's watchdog and the drone aborts the mission about 3 seconds later. A mission can end
# aborted as well as completed, and it is also over when another client clears it (INACTIVE).
state = d.mission.wait_until_done()
print(f"Mission ended with state {state.name}")

d.disconnect()
