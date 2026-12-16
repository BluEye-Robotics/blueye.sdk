import logging
import logging.handlers

from blueye.sdk import Drone
from blueye.sdk.mission import create_waypoint_instruction, prepare_new_mission

# Publish runtime logs over TCP (including mission status notifications)
logger = logging.getLogger("blueye.sdk")
logger.setLevel(logging.DEBUG)
socket_handler = logging.handlers.SocketHandler(
    "localhost", logging.handlers.DEFAULT_TCP_LOGGING_PORT
)
logger.addHandler(socket_handler)

# Create some waypoints in a (roughly) square pattern. The depth of 0 keeps the drone at the
# surface between them. Blunux versions before 6.0 ignore it and keep the drone's depth.
#    10.4174°E           10.4176°E
#    B ------------------ C 63.4418°N
#    |                    |
#    |                    |
#    |                    |
#    A ------------------ D 63.4415°N
wp_a = create_waypoint_instruction("Point A", 63.4415, 10.4174, 0)
wp_b = create_waypoint_instruction("Point B", 63.4418, 10.4174, 0)
wp_c = create_waypoint_instruction("Point C", 63.4418, 10.4176, 0)
wp_d = create_waypoint_instruction("Point D", 63.4415, 10.4176, 0)


# Create a mission with the instructions
mission = prepare_new_mission(
    instruction_list=[wp_a, wp_b, wp_c, wp_d, wp_a],
    mission_id=0,
    mission_name="Go to waypoints",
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
