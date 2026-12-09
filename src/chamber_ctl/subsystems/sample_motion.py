import argparse
import socket
import threading
import time
import queue
import math
import traceback
import uuid

import ipi_ecs.core.daemon as daemon
import ipi_ecs.core.tcp as tcp
import ipi_ecs.dds.client as client
import ipi_ecs.dds.magics as magics
import ipi_ecs.dds.types as types
from ipi_ecs.subsystems.experiment_client import ExperimentClient, RunState
from ipi_ecs.dds.resources import ActivityResourcePolicy, ResourceRequirement, RESOURCE_ACTIVITY, RESOURCE_OPERATOR
from ipi_ecs.dds.subsystem import StatusItem
from ipi_ecs.dds.magics import OP_OK
from ipi_ecs.logging.client import LogClient

from chamber_ctl.subsystems import uuids
from chamber_ctl.subsystems.exposure_controller import ExposureSettings


STEPS_PER_ROT = 1600.0
LIN_LENGTH = 90.0 / (2.54 / STEPS_PER_ROT) # Length / (pitch / steps per revolution)

PI_ADDR = ("10.11.13.225", 11755)
PORT = 11756
CONNECTION_TIMEOUT_SECONDS = 15.0

STATE_IDLE = 0
STATE_HOMING = 1
STATE_MOVING = 2
STATE_OFFLINE = 3

#print(LIN_LENGTH)

EXPOSURE_OFFSET_Z = 88
EXPOSURE_OFFSET_X = -1

HOME_POS = 74
HOME_ANGLE = -58

#SAMPLE_SLOT_ORDER = [11, 4, 10, 3, 0, 5, 9, 2, 1, 6, 8, 7]
SAMPLE_SLOT_ORDER = [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11]
SAMPLE_TH_TOL = 0.1
SAMPLE_Z_TOL = 1.0


def _angle_delta(a: float, b: float) -> float:
    return (a - b + math.pi) % (2.0 * math.pi) - math.pi

def move_r_to_x_y(radius, x, y):
    if y == 0:
        return (0, radius)
    
    #print(f"move_r_to_x_y: radius={radius}, x={x}, y={y}")
    
    #print(y / radius)
    angle = math.asin(y / radius)
    displacement = math.cos(angle) * radius

    return (angle, x - displacement) # target rot angle, lin position

class StepperClient:
    def __init__(self, port, addr):
        self.__sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.__bind_port = port
        self.__server_address = addr
        self.__last_reply = 0
        self.__shutdown = False
        self.__online = False
        self.__last_ack_seq = -1
        self.__next_seq = 0
        self.__enabled = False
        self.__connection_error = "waiting for sample stage response"
        self.__connection_lock = threading.Lock()
        self.__pending_command = None
        self.__discarded_through_seq = -1
        self.__discarded_command_error = None

        self.__positions = {0: 0, 1: 0}
        self.__moving = {0: False, 1: False}
        self.__home = {0: None, 1: None}

        self.__command_queue = queue.Queue()

        self.__receiver = threading.Thread(target=self.__receive_thread, daemon=True) 
        self.__receiver.start()

        self.__connection = threading.Thread(target=self.__connection_thread, daemon=True) 
        self.__connection.start()

    def is_shutdown(self):
        return self.__shutdown

    def close(self):
        print("Shutting down client...")
        self.__shutdown = True
        time.sleep(1)

        #self.__connection.join()
        #self.__receiver.join()

        self.__sock.close()

    def __connection_thread(self):
        print("Starting connection thread!")

        while not self.__shutdown:
            self.__send_data()
            time.sleep(0.01)

    def __mark_offline_locked(self, detail):
        changed = self.__online or self.__connection_error != detail
        self.__online = False
        self.__connection_error = detail

        if self.__last_ack_seq < self.__next_seq - 1:
            self.__discarded_through_seq = self.__next_seq - 1
            self.__discarded_command_error = detail

        self.__pending_command = None
        while True:
            try:
                self.__command_queue.get_nowait()
            except queue.Empty:
                break
        return changed

    def __mark_offline(self, detail):
        with self.__connection_lock:
            changed = self.__mark_offline_locked(detail)

        if changed and not self.__shutdown:
            print(f"Sample stage connection error: {detail}")

    def __mark_online(self):
        with self.__connection_lock:
            self.__last_reply = time.time()
            self.__online = True
            self.__connection_error = None

    def __send_data(self):
        try:
            if not self.is_online():
                self.__sock.sendto(b"REQ_CONN", self.__server_address)
                time.sleep(1)

            else:
                with self.__connection_lock:
                    if not self.__online:
                        return
                    if self.__pending_command is None:
                        try:
                            self.__pending_command = self.__command_queue.get_nowait()
                        except queue.Empty:
                            return
                    command = self.__pending_command

                self.__sock.sendto(command, self.__server_address)
                with self.__connection_lock:
                    if self.__pending_command == command:
                        self.__pending_command = None

        except OSError as exc:
            if not self.__shutdown:
                self.__mark_offline(f"send failed: {exc}")
                time.sleep(0.1)


    def __receive_thread(self):
        print(f"Binding port {self.__bind_port} for incoming connections")
        try:
            self.__sock.bind(("0.0.0.0", self.__bind_port))
        except OSError as exc:
            self.__mark_offline(f"bind failed: {exc}")
            return

        while not self.__shutdown:
            self.__receive()

    def __receive(self):
        try:
            data, _addr = self.__sock.recvfrom(1024)
            data_str = data.decode("utf-8")

            #print(data_str)
            self.__parse(data_str)
            self.__mark_online()
        except OSError as exc:
            if not self.__shutdown:
                self.__mark_offline(f"receive failed: {exc}")
                time.sleep(0.1)
        except (UnicodeDecodeError, ValueError, IndexError) as exc:
            self.__mark_offline(f"invalid response: {exc}")
            time.sleep(0.1)

    def __parse(self, data : str):
        blocks = data.strip().split(';')

        for block in blocks:
            if len(block) == 0:
                continue

            tokens = block.split(',')
            b_type = tokens[0]

            #print(b_type)

            if b_type == 'S':
                with self.__connection_lock:
                    self.__last_ack_seq = int(tokens[1])
                continue
            elif b_type == 'E':
                self.__enabled = tokens[1] == "True"
                continue

            stepper = int(tokens[1])

            if b_type == 'P':
                self.__positions[stepper] = int(tokens[2])
            elif b_type == 'M':
                self.__moving[stepper] = tokens[2] == "True"
            elif b_type == 'H':
                self.__home[stepper] = int(tokens[2]) if tokens[2] != "None" else None
            

    def __queue_command(self, command, args):
        args_str = ','.join(str(arg) for arg in args)
        self.is_online()

        with self.__connection_lock:
            if not self.__online:
                detail = self.__connection_error or "connection unavailable"
                raise ConnectionError(f"Sample stage offline: {detail}")

            to_send = (f"{self.__next_seq},{command},{args_str}").encode("utf-8")
            self.__command_queue.put(to_send)
            self.__next_seq += 1

    def queue_move(self, stepper, steps):
        self.__queue_command("MOVE", [stepper, int(steps)])

    def queue_set(self, stepper, steps):
        self.__queue_command("SET", [stepper, steps])

    def queue_home(self, stepper, home, speed):
        self.__queue_command("HOME", [stepper, ("T" if home else "F"), int(speed)])

    def get_position(self, stepper):
        return self.__positions[stepper]
    
    def get_home(self, stepper):
        return self.__home[stepper]
    
    def is_moving(self, stepper = None):
        if stepper is None:
            for s in self.__moving.values():
                if s:
                    return True
            return False
        
        return self.__moving[stepper]
    
    def wait_flush(self, timeout = 60):
        with self.__connection_lock:
            target_sequence = self.__next_seq - 1

        start_time = time.time()
        while (
            self.__pending_command is not None or not self.__command_queue.empty()
        ):
            self.__raise_if_command_discarded(target_sequence)
            self.raise_if_offline()
            if (time.time() - start_time) >= timeout:
                raise TimeoutError("Timed out")
            time.sleep(0.01)

        self.__raise_if_command_discarded(target_sequence)
        self.raise_if_offline()
        
    def wait_ack(self, timeout = 60):
        self.wait_flush(timeout)

        with self.__connection_lock:
            target_sequence = self.__next_seq - 1

        start_time = time.time()
        while self.__last_ack_seq < target_sequence:
            self.__raise_if_command_discarded(target_sequence)
            self.raise_if_offline()
            if (time.time() - start_time) >= timeout:
                raise TimeoutError("Timed out")
            time.sleep(0.01)

    def __raise_if_command_discarded(self, target_sequence):
        with self.__connection_lock:
            if (
                target_sequence < 0
                or target_sequence > self.__discarded_through_seq
            ):
                return
            detail = self.__discarded_command_error or "connection lost"

        raise ConnectionError(
            f"Sample stage command discarded after connection loss: {detail}"
        )

    def is_online(self):
        detail = None
        changed = False
        with self.__connection_lock:
            if (
                self.__online
                and time.time() - self.__last_reply >= CONNECTION_TIMEOUT_SECONDS
            ):
                detail = (
                    f"connection timed out after {CONNECTION_TIMEOUT_SECONDS:g} s"
                )
                changed = self.__mark_offline_locked(detail)
            online = self.__online

        if changed and not self.__shutdown:
            print(f"Sample stage connection error: {detail}")
        return online

    def get_connection_error(self):
        self.is_online()
        with self.__connection_lock:
            return self.__connection_error

    def raise_if_offline(self):
        if self.is_online():
            return

        detail = self.get_connection_error() or "connection unavailable"
        raise ConnectionError(f"Sample stage offline: {detail}")
    
    def is_enabled(self):
        return self.__enabled
    
def calc_target_pose_for_sample_index(sample_index: int, offset = [0, 0], samples = None):
    #print(f"Calculating target pose for sample index {sample_index} with offset {offset}")
    sample = samples[sample_index]
    th, z = move_r_to_x_y(
        sample['radius'],
        EXPOSURE_OFFSET_Z + offset[0],
        EXPOSURE_OFFSET_X + offset[1],
    )

    th += (sample['angle'] / 360.0) * math.pi * 2
    z = min(z, 89.5)

    return th, z
    
class StageProvider:
    def __init__(self):
        self.__build_sample_data()

    def goto_sample(self, sample, offset = [0, 0]):
        pass
    
    def home(self):
        pass

    def home_rot(self):
        pass

    def move_to(self, th, z):
        pass

    def get_position(self):
        return (0, 0)
    
    def wait_idle(self):
        pass

    def get_state(self):
        return STATE_IDLE

    def get_connection_error(self):
        return None
    
    def is_enabled(self):
        return False
    
    def is_at_limit(self):
        return False

    def is_linear_homed(self):
        return False

    def get_homing_error(self):
        return None
    
    def clear_homing_error(self):
        pass
    
    def close(self):
        pass

    def get_slot_count(self):
        return len(SAMPLE_SLOT_ORDER)

    def slot_to_sample_index(self, slot: int):
        if slot < 0 or slot >= len(SAMPLE_SLOT_ORDER):
            return None
        return SAMPLE_SLOT_ORDER[slot]

    def calc_target_pose_for_sample_index(self, sample_index: int, offset = [0, 0]):
        return calc_target_pose_for_sample_index(sample_index, offset, self._samples)

    def calc_target_pose_for_slot(self, slot: int, offset = [0, 0]):
        sample_index = self.slot_to_sample_index(slot)
        if sample_index is None:
            raise ValueError(f"Invalid sample slot: {slot}")

        return self.calc_target_pose_for_sample_index(sample_index, offset)

    def __build_sample_data(self):
        self._samples = []
        inner_radius_mm = 0.835 * 25.4
        outer_radius_mm = 1.645 * 25.4

        s_i = 0
        
        #Outer targets (processed first)
        for quadrant in range(4):
            base_angle = 90 * quadrant
            for i, offset in enumerate([21.04, 68.96]):
                angle = base_angle + offset
                self._samples.append({
                    'ring': 2,
                    'position': quadrant * 2 + i,
                    'angle': angle,
                    'label': f"{s_i}",
                    'radius': outer_radius_mm,
                })
                s_i += 1

        #Inner targets (processed second)
        for quadrant in range(4):
            angle = 45 + 90 * quadrant
            self._samples.append({
                'ring': 1,
                'position': quadrant,
                'angle': angle,
                'label': f"{s_i}",
                'radius': inner_radius_mm,
            })
            s_i += 1

class PiStageController(StageProvider):
    def __init__(self, client : StepperClient, logger: LogClient):
        super().__init__()

        self.__client = client
        self.__logger = logger
        self.__opqueue = queue.Queue()
        self.__shutdown_flag = False

        self.__busy = False
        self.__state = STATE_IDLE
        self.__last_homing_error = None
        self.__linear_homed = False

        self.__daemon = daemon.Daemon()
        self.__daemon.add(self.__worker)
        self.__daemon.start()

    def __worker(self, stop_flag: daemon.StopFlag):
        while stop_flag.run():
            if not self.__client.is_online():
                self.__state = STATE_OFFLINE
                while True:
                    try:
                        self.__opqueue.get_nowait()
                    except queue.Empty:
                        break
                time.sleep(1)
                continue
            elif self.__state == STATE_OFFLINE:
                self.__state = STATE_IDLE
                

            if not self.__opqueue.empty():
                self.__busy = True
                func, args = self.__opqueue.get()
                try:
                    func(*args)
                    if func.__name__ in ("__homing_routine", "__rot_homing_routine"):
                        self.__last_homing_error = None
                except Exception as exc:
                    if func.__name__ in ("__homing_routine", "__rot_homing_routine"):
                        self.__last_homing_error = str(exc)
                    self.__state = STATE_IDLE
                    print(f"Sample motion operation failed: {exc}")
                    self.__logger.log(f"Sample motion operation failed: {exc}", level="ERROR", subsystem="Stage Controller")
                    continue
                finally:
                    self.__busy = False
                self.__state = STATE_IDLE

            time.sleep(0.1)

    def __wait_until_stopped(self):
        while self.__client.is_moving():
            self.__client.raise_if_offline()
            time.sleep(0.1)
        self.__client.raise_if_offline()

    def __move_blocking(self, stepper, target, timeout = 1.0):
        target = int(target)
        self.__client.queue_move(stepper, target)
        self.__client.wait_flush()

        start_time = time.time()
        self.__client.wait_ack()
        while not self.__client.is_moving() and (time.time() - start_time) < timeout:
            self.__client.raise_if_offline()
            time.sleep(0.1)

        self.__wait_until_stopped()

        start_time = time.time()
        while self.__client.get_position(stepper) != target and (time.time() - start_time) < timeout:
            self.__client.raise_if_offline()
            time.sleep(0.1)

        if (time.time() - start_time) > timeout:
            self.__logger.log("Timeout while waiting for motion", level="ERROR", subsystem="Stage Controller")
            raise TimeoutError("Timeout while waiting for motion")
        
    def __homing_routine(self):
        self.__state = STATE_HOMING

        self.__home_lin()

        self.__rot_homing_routine()

        self.__state = STATE_IDLE

    def __rot_homing_routine(self):
        MAX_ATTEMPTS = 3
        self.__state = STATE_HOMING

        for i in range(MAX_ATTEMPTS):
            if self.__home_rot():
                break
            else:
                print(f"Rot homing attempt {i+1} failed, retrying...")
                self.__logger.log(f"Rot homing attempt {i+1} failed, retrying...", level="WARNING", subsystem="Stage Controller")
                time.sleep(0.5)
        else:
            self.__logger.log("Rot homing failed after multiple attempts!", level="ERROR", subsystem="Stage Controller")
            raise Exception("Rot homing failed after multiple attempts!")

        self.__state = STATE_IDLE
        
    def __home_lin(self):
        self.__client.queue_move(0, 0)
        self.__client.wait_ack()
        time.sleep(0.5)
        self.__wait_until_stopped()

        self.__client.queue_set(0, 0)
        self.__client.queue_set(1, 0)
        self.__client.wait_ack()

        self.__move_blocking(1, LIN_LENGTH * 1.2)
        self.__client.queue_set(1, 0)
        self.__client.queue_move(1, 0)
        self.__client.wait_ack()
        self.__linear_homed = True
       
    def __home_rot(self):
        TOL_FAST_SLOW = 30000.0 # deg
        TOL_SLOW_SLOW = 1.0 # deg
        self.__move_blocking(1, -HOME_POS / (2.54 / STEPS_PER_ROT))
        self.__move_blocking(0, 0)
        time.sleep(0.1)

        self.__client.queue_set(0, 0)

        self.__client.queue_home(0, True, 400)
        self.__client.queue_move(0, STEPS_PER_ROT * 1.2)
        self.__client.wait_ack()

        time.sleep(0.5)
        self.__wait_until_stopped()

        h_pos = self.__client.get_home(0)
        if h_pos is None:
            raise Exception("Could not home rot!")

        print(f"Rot home position FAST: {h_pos / STEPS_PER_ROT * 360.0} deg")
        self.__logger.log(f"Rot home position FAST: {h_pos / STEPS_PER_ROT * 360.0} deg", level="INFO", subsystem="Stage Controller")
        h_fast = h_pos

        self.__move_blocking(0, STEPS_PER_ROT * -0.2)
        self.__move_blocking(0, STEPS_PER_ROT * -0.1)

        self.__client.queue_set(0, 0)
        self.__client.queue_move(0, 0)
        self.__client.wait_ack()

        self.__client.queue_home(0, True, 50)
        self.__client.queue_move(0, STEPS_PER_ROT * 0.3)
        self.__client.wait_ack()

        time.sleep(0.5)
        self.__wait_until_stopped()

        h_pos = self.__client.get_home(0)
        if h_pos is None:
            raise Exception("Could not home rot!")

        print(f"Rot home position SLOW (A): {h_pos / STEPS_PER_ROT * 360.0} deg")
        self.__logger.log(f"Rot home position SLOW (A): {h_pos / STEPS_PER_ROT * 360.0} deg", level="INFO", subsystem="Stage Controller")
        h_a = h_pos

        self.__client.queue_set(0, h_pos)
        self.__client.queue_move(0, h_pos)
        self.__client.wait_ack()

        self.__move_blocking(0, STEPS_PER_ROT * -0.1)
        self.__move_blocking(0, 0)

        self.__client.queue_home(0, True, 50)
        self.__client.queue_move(0, STEPS_PER_ROT * 0.3)
        self.__client.wait_ack()

        time.sleep(0.5)
        self.__wait_until_stopped()

        h_pos = self.__client.get_home(0)
        if h_pos is None:
            raise Exception("Could not home rot!")

        print(f"Rot home position SLOW (B): {h_pos / STEPS_PER_ROT * 360.0} deg")
        self.__logger.log(f"Rot home position SLOW (B): {h_pos / STEPS_PER_ROT * 360.0} deg", level="INFO", subsystem="Stage Controller")
        h_b = h_pos

        """
        self.__client.queue_set(0, h_pos)
        self.__client.queue_move(0, h_pos)
        self.__client.wait_ack()

        
        self.__move_blocking(0, STEPS_PER_ROT * -0.2)
        self.__move_blocking(0, STEPS_PER_ROT * -0.1)

        self.__client.queue_home(0, True, 50)
        self.__client.queue_move(0, STEPS_PER_ROT * 0.3)
        self.__client.wait_ack()

        time.sleep(0.5)
        while self.__client.is_moving():
            time.sleep(0.1)

        h_pos = self.__client.get_home(0)
        if h_pos is None:
            raise Exception("Could not home rot!")

        print(f"Rot home position SLOW (C): {h_pos / STEPS_PER_ROT * 360.0} deg")
        self.__logger.log(f"Rot home position SLOW (C): {h_pos / STEPS_PER_ROT * 360.0} deg", level="INFO", subsystem="Stage Controller")
        h_c = h_pos
        """


        if abs(h_fast - h_a) > (TOL_FAST_SLOW / 360.0 * STEPS_PER_ROT):
            time.sleep(0.5)
            self.__client.queue_set(0, math.floor(-STEPS_PER_ROT * (HOME_ANGLE / 360.0)))
            self.__client.wait_ack()
            return False

        if abs(h_a - h_b) > (TOL_SLOW_SLOW / 360.0 * STEPS_PER_ROT):
            time.sleep(0.5)
            self.__client.queue_set(0, math.floor(-STEPS_PER_ROT * (HOME_ANGLE / 360.0)))
            self.__client.wait_ack()
            return False

        self.__client.queue_set(0, 0)
        self.__client.wait_ack()
        
        self.__move_blocking(0, STEPS_PER_ROT * (HOME_ANGLE / 360.0))
        self.__client.queue_set(0, 0)
        self.__client.queue_move(0, 0)
        self.__client.wait_ack()
        time.sleep(0.5)

        return True

    def __shortest_path(self, a2):
        a1 = (-self.__client.get_position(0) / STEPS_PER_ROT) * 2 * math.pi

        a1_clamped = a1 % (2.0 * math.pi)
        a1_clamped += 2.0 * math.pi if a1_clamped < 0 else 0

        nt = a2 + a1 - a1_clamped
        if a2 - a1_clamped > math.pi:
            nt -= 2.0 * math.pi
        if a2 - a1_clamped < -math.pi:
            nt += 2.0 * math.pi

        return nt
    
    def __move(self, th, z):
        self.__state = STATE_MOVING

        self.__client.queue_move(1, -z / (2.54 / STEPS_PER_ROT))
        th1 = self.__shortest_path(th)
        self.__move_blocking(0, (-th1 / (math.pi * 2)) * STEPS_PER_ROT)

        self.__state = STATE_IDLE

    def __rotate_sample_routine(self, sample_index, offset = [0, 0]):
        th, z = self.calc_target_pose_for_sample_index(sample_index, offset)

        self.__move(th, z)

    def __queue_operation(self, func, args):
        self.__client.raise_if_offline()
        self.__opqueue.put((func, args))
        time.sleep(0.1)

    def goto_sample(self, sample, offset = [0, 0]):
        #if self.__state != STATE_IDLE:
        #    return False

        self.__queue_operation(self.__rotate_sample_routine, (sample, offset))

    
    def home(self):
        #if self.__state != STATE_IDLE:
        #    return False

        self.__queue_operation(self.__homing_routine, ())

    def home_rot(self):
        #if self.__state != STATE_IDLE:
        #    return False

        self.__queue_operation(self.__rot_homing_routine, ())

    def move_to(self, th, z):
        #if self.__state != STATE_IDLE:
        #    return False

        self.__queue_operation(self.__move, (th, z))

    def get_position(self):
        th = (-self.__client.get_position(0) / STEPS_PER_ROT) * 2 * math.pi
        z = -self.__client.get_position(1) * (2.54 / STEPS_PER_ROT)

        return (th, z)
    
    def wait_idle(self):
        while True:
            state = self.get_state()
            if state == STATE_IDLE:
                return
            if state == STATE_OFFLINE:
                detail = self.get_connection_error() or "connection unavailable"
                raise ConnectionError(f"Sample stage offline: {detail}")
            time.sleep(0.1)

    def get_state(self):
        if not self.__client.is_online():
            return STATE_OFFLINE
        if self.__state == STATE_IDLE and (self.__busy or not self.__opqueue.empty() or self.__client.is_moving()):
            return STATE_MOVING
        return self.__state

    def get_connection_error(self):
        return self.__client.get_connection_error()
    
    def is_enabled(self):
        return self.__client.is_enabled()
    
    def is_at_limit(self):
        return (-self.__client.get_position(1) * (2.54 / STEPS_PER_ROT)) >= 89.45

    def is_linear_homed(self):
        return self.__linear_homed
    
    def get_homing_error(self):
        return self.__last_homing_error
    
    def clear_homing_error(self):
        self.__last_homing_error = None
    
    def close(self):
        self.__daemon.stop()
        self.__client.close()
    

class MockStageController(StageProvider):
    def __init__(self):
        super().__init__()
        self.__lock = threading.RLock()
        self.__idle = threading.Event()
        self.__idle.set()
        self.__closed = False
        self.position = [0.0, 0.0]
        self.__target_position = [0.0, 0.0]
        self.__state = STATE_IDLE

        self.__daemon = daemon.Daemon()
        self.__daemon.add(self.__motion_thread)
        self.__daemon.start()

    def __motion_thread(self, stop_flag: daemon.StopFlag):
        last_t = time.monotonic()
        while stop_flag.run():
            t = time.monotonic()
            self.__advance(max(0.0, t - last_t))
            last_t = t
            time.sleep(0.01)

    def __advance(self, dt):
        with self.__lock:
            if self.__closed:
                return
            for axis, speed in enumerate((0.5, 10.0)):  # rad/s and mm/s
                delta = self.__target_position[axis] - self.position[axis]
                distance = speed * dt
                if abs(delta) <= distance:
                    self.position[axis] = self.__target_position[axis]
                else:
                    self.position[axis] += distance if delta > 0 else -distance
            if self.position == self.__target_position:
                self.__state = STATE_IDLE
                self.__idle.set()

    def __move_target(self, th, z, state):
        with self.__lock:
            if self.__closed:
                raise ConnectionError("Simulated sample stage is closed.")
            self.__target_position = [float(th), float(z)]
            self.__state = STATE_IDLE if self.position == self.__target_position else state
            if self.__state == STATE_IDLE:
                self.__idle.set()
            else:
                self.__idle.clear()

    def goto_sample(self, sample, offset = [0, 0]):
        th, z = self.calc_target_pose_for_sample_index(sample, offset)
        self.move_to(th, z)

    def home(self):
        self.__move_target(0.0, 0.0, STATE_HOMING)

    def home_rot(self):
        with self.__lock:
            self.__move_target(0.0, self.position[1], STATE_HOMING)

    def move_to(self, th, z):
        self.__move_target(th, z, STATE_MOVING)

    def get_position(self):
        with self.__lock:
            return list(self.position)
    
    def wait_idle(self):
        self.__idle.wait()
        with self.__lock:
            if self.__closed:
                raise ConnectionError("Simulated sample stage closed before motion completed.")

    def get_state(self):
        with self.__lock:
            return self.__state
    
    def is_enabled(self):
        with self.__lock:
            return not self.__closed

    def is_linear_homed(self):
        return True
    
    def get_homing_error(self):
        return None
    
    def clear_homing_error(self):
        pass
    
    def close(self):
        with self.__lock:
            self.__closed = True
            self.__target_position = list(self.position)
            self.__state = STATE_OFFLINE
            self.__idle.set()
        self.__daemon.stop()


def create_hardware_provider(logger: LogClient) -> StageProvider:
    return PiStageController(StepperClient(PORT, PI_ADDR), logger)


def create_simulated_provider(logger: LogClient) -> StageProvider:
    return MockStageController()


class SampleMotionSubsystem(ExperimentClient):
    def __init__(self, stage_factory=None):
        print("Initializing sample motion subsystem...")
        self.__run = True
        self.__connected = False
        self.__did_config = False
        self.__subsystem = None
        self.__control_lock = threading.RLock()
        self.__control_claims = {}

        self.__offset = [0.0, 0.0]
        self.__target_slot = -1

        self.__position_publisher = None
        self.__offset_kv = None
        self.__sample_kv = None
        self.__enabled_publisher = None
        self.__status_publisher = None
        self.__status_item_cache = dict()

        self.__op_queue = queue.Queue()

        self.__exp_active = False
        self.__exp_selected_slot = None
        self.__preinit_handle = None
        self.__start_handle = None
        self.__stop_handle = None
        self.__pending_stop = False

        c_uuid = uuid.uuid4()
        self.__logger_sock = tcp.TCPClientSocket()
        self.__logger_sock.connect(("127.0.0.1", 11751))
        self.__logger_sock.start()

        self.__logger = LogClient(self.__logger_sock, origin_uuid=c_uuid)

        super().__init__("exposure", "Sample Motion", self.__logger)
        self.register_experiment_settings_type(ExposureSettings)

        factory = create_hardware_provider if stage_factory is None else stage_factory
        self.__stage: StageProvider = factory(self.__logger)
        self.__log(f"Initialized sample motion with {type(self.__stage).__name__} backend.")

        self.__client = client.DDSClient(c_uuid, logger=self.__logger)
        self.__client.when_ready().then(self.__on_ready)

        self.__daemon = daemon.Daemon(exception_handler=self.handle_exception)
        self.__daemon.add(self.__worker_thread)
        self.__daemon.add(self.__publisher_thread)
        self.__daemon.start()

    def __log(self, msg, level="INFO", **data):
        if self.__logger is None:
            print(level, msg)
            return
        self.__logger.log(msg, level=level, l_type="SW", subsystem="Sample Motion Controller", **data)

    def handle_exception(self, e: Exception):
        self.__log("Caught exception on daemon thread!", level="ERROR")
        for line in traceback.format_exception(None, e, e.__traceback__):
            for split in line.split('\n'):
                if split:
                    self.__log(split, level="ERROR")

    def __on_ready(self, _=None):
        if self.__did_config:
            return

        self.__did_config = True
        handle = self.__client.register_subsystem("Sample Motion", uuids.UUID_SAMPLE_MOTION_CONTROLLER)
        self.__on_got_subsystem(handle)

    def __on_got_subsystem(self, handle: client._RegisteredSubsystemHandle):
        self.__subsystem = handle
        control = handle.add_resource(b"control", ActivityResourcePolicy())
        control.on_claim(self.__on_control_claim).on_release(self.__on_control_release).on_recover(self.__on_control_recover)
        ordinary = [ResourceRequirement(b"control", (RESOURCE_ACTIVITY, RESOURCE_OPERATOR))]

        self.__sample_kv = handle.add_kv_handler(b"sample")
        self.__sample_kv.set_type(types.IntegerTypeSpecifier())
        self.__sample_kv.on_get(self.__on_sample_read)

        self.__position_publisher = handle.get_kv_property(b"position", False, True, True)
        self.__position_publisher.set_type(types.VectorTypeSpecifier(types.FloatTypeSpecifier(), 2))

        self.__offset_kv = handle.add_kv_handler(b"offset")
        self.__offset_kv.set_type(types.VectorTypeSpecifier(types.FloatTypeSpecifier(), 2))
        self.__offset_kv.on_get(self.__on_offset_read)
        self.__offset_kv.on_set(self.__on_offset_write)
        self.__offset_kv.set_write_resources(ordinary).on_set_request(self.__on_offset_request)

        self.__enabled_publisher = handle.get_kv_property(b"enabled", False, True, True)
        self.__enabled_publisher.set_type(types.IntegerTypeSpecifier())

        self.__status_publisher = handle.get_kv_property(b"status", False, True, True)
        self.__status_publisher.set_type(types.IntegerTypeSpecifier())

        handle.add_event_handler(b"goto_sample").set_resources(ordinary).on_called(self.__on_goto_sample_event).set_types(
            types.IntegerTypeSpecifier(),
            types.ByteTypeSpecifier(),
        )
        handle.add_event_handler(b"goto").set_resources(ordinary).on_called(self.__on_goto_event).set_types(
            types.VectorTypeSpecifier(types.FloatTypeSpecifier(), 2),
            types.ByteTypeSpecifier(),
        )
        handle.add_event_handler(b"home_sample").set_resources(ordinary).on_called(self.__on_home_event)
        handle.add_event_handler(b"home_rot_sample").set_resources(ordinary).on_called(self.__on_home_rot_event)

        self._setup_subsystem(handle, resource_name=b"control")
        handle.register_resources().catch(lambda *args, **kwargs: self.__log(f"Sample control registration failed: {args} {kwargs}", level="ERROR"))

        self.__connected = True
        self.__log("Sample Motion DDS endpoints configured.")

    @staticmethod
    def __check_control(handle, *, begin=False):
        context = handle.get_context() if handle is not None and hasattr(handle, "get_context") else None
        if context is not None:
            context.begin() if begin else context.check_active()

    def __on_control_claim(self, _requester, claim, handle):
        with self.__control_lock:
            self.__control_claims[claim.get_uuid()] = claim
        handle.ret()

    def __on_control_release(self, claim, _reason, handle):
        with self.__control_lock:
            self.__control_claims.pop(claim.get_uuid(), None)
        # This stage has no stop primitive. A queue barrier prevents admission
        # cleanup from claiming completion while previously issued motion runs.
        self.__op_queue.put(("control_cleanup", claim.get_mode() == RESOURCE_ACTIVITY, handle))

    def __on_control_recover(self, _action, handle):
        with self.__control_lock:
            self.__control_claims.clear()
        self.__op_queue.put(("control_cleanup", True, handle))

    def __on_offset_request(self, requester, value, handle):
        self.__op_queue.put(("offset", (requester, value), handle))

    def __parse_selected_slot(self, settings: ExposureSettings):
        raw_sample = settings.get_sample()
        if raw_sample is None:
            return None

        s = str(raw_sample).strip()
        if s == "":
            return None

        try:
            slot = int(s)
        except ValueError:
            return None

        if slot < 0 or slot >= self.__stage.get_slot_count():
            return None

        return slot

    def _can_start(self, settings: ExposureSettings, state: RunState) -> tuple[bool, bytes]:
        slot = self.__parse_selected_slot(settings)
        if slot is None:
            return False, b"Experiment sample must be a valid 0-based slot index."

        if self.__stage.get_state() == STATE_OFFLINE:
            return False, b"Stage is offline."

        if not self.__stage.is_linear_homed():
            return False, b"Linear axis is not homed."

        self.__exp_selected_slot = slot
        return True, OP_OK

    def _on_preinit(self, handle):
        if self.__exp_selected_slot is None:
            return False, b"No target sample slot selected for preinit."

        self.__exp_active = True
        self.__preinit_handle = handle
        self.__op_queue.put(("exp_preinit", int(self.__exp_selected_slot), handle))
        return True, f": preinit accepted, targeting sample slot {self.__exp_selected_slot}.".encode("utf-8")

    def _on_start(self, handle):
        self.__start_handle = handle
        return True, b": start acknowledged."

    def _on_stop(self, handle):
        self.__stop_handle = handle
        self.__pending_stop = True
        return True, b": stop acknowledged."

    def _on_continue_state(self):
        print(f"Continue state check: preinit_handle={self.__preinit_handle}, start_handle={self.__start_handle}, stop_handle={self.__stop_handle}, exp_active={self.__exp_active}, exp_selected_slot={self.__exp_selected_slot}")
        if self.__preinit_handle is not None or self.__start_handle is not None or self.__stop_handle is not None:
            return True, self.EXP_IN_PROGRESS

        if not self.__exp_active or self.__exp_selected_slot is None:
            return False, b"Experiment state is not active."

        if not self.__stage.is_enabled():
            return False, b"Sample stage is disabled."
        if not self.__stage.is_linear_homed():
            return False, b"Sample stage linear axis is not homed."
        if self.__stage.get_state() != STATE_IDLE:
            return False, b"Sample stage is not stationary and ready."

        current_slot = self.__resolve_current_slot()
        if current_slot == self.__exp_selected_slot:
            return True, self.EXP_IN_PROGRESS

        return False, f"Sample stage moved off required slot {self.__exp_selected_slot}; current slot is {current_slot}.".encode("utf-8")

    def __fail_preinit(self, reason: bytes):
        self.__exp_active = False
        self.__exp_selected_slot = None
        if self.__preinit_handle is not None:
            self.__preinit_handle.fail(reason)
            self.__preinit_handle = None

    def __put_status_item_if_changed(self, code: int, severity: int, message: str):
        if self.__subsystem is None:
            return

        status = (severity, message)
        if self.__status_item_cache.get(code) == status:
            return

        self.__subsystem.put_status_item(StatusItem(severity, code, message))
        self.__status_item_cache[code] = status

    def __clear_status_item_if_exists(self, code: int):
        if self.__subsystem is None:
            return

        if self.__subsystem.get_status_item_exists(code):
            self.__subsystem.clear_status_item(code)

        self.__status_item_cache.pop(code, None)

    def __update_status_items(self):
        state = self.__stage.get_state()
        if state == STATE_HOMING:
            self.__put_status_item_if_changed(0, StatusItem.STATE_INFO, "Homing")
        elif state == STATE_MOVING:
            self.__put_status_item_if_changed(0, StatusItem.STATE_INFO, "Moving")
        elif state == STATE_OFFLINE:
            self.__put_status_item_if_changed(0, StatusItem.STATE_WARN, "Offline")
        else:
            self.__put_status_item_if_changed(0, StatusItem.STATE_INFO, "Idle")

        current_slot = -1 if state == STATE_OFFLINE else self.__resolve_current_slot()
        current_sample_msg = f"Current sample: {current_slot}" if current_slot >= 0 else "Current sample: unknown"
        self.__put_status_item_if_changed(1, StatusItem.STATE_INFO, current_sample_msg)

        if state == STATE_OFFLINE:
            detail = self.__stage.get_connection_error()
            message = "Sample stage offline"
            if detail:
                message += f": {detail}"
            self.__put_status_item_if_changed(100, StatusItem.STATE_ALARM, message)
        else:
            self.__clear_status_item_if_exists(100)

        if not self.__stage.is_linear_homed():
            self.__put_status_item_if_changed(101, StatusItem.STATE_WARN, "Linear axis not homed")
        else:
            self.__clear_status_item_if_exists(101)

        homing_error = self.__stage.get_homing_error()
        if homing_error:
            self.__put_status_item_if_changed(200, StatusItem.STATE_ALARM, f"Homing error: {homing_error}")
        else:
            self.__clear_status_item_if_exists(200)

    def __resolve_current_slot(self):
        if self.__stage.get_state() == STATE_OFFLINE:
            return -1

        th, z = self.__stage.get_position()

        best_slot = -1
        best_err = None
        for slot in range(self.__stage.get_slot_count()):
            try:
                s_th, s_z = self.__stage.calc_target_pose_for_slot(slot, self.__offset)
            except Exception:
                # Slot cannot be reached physically
                continue

            
            th_err = abs(_angle_delta(th, s_th))
            z_err = abs(z - s_z)

            if th_err <= SAMPLE_TH_TOL and z_err <= SAMPLE_Z_TOL:
                err = th_err + z_err
                if best_err is None or err < best_err:
                    best_err = err
                    best_slot = slot

        return best_slot

    def __on_sample_read(self, _requester):
        return (magics.TRANSOP_STATE_OK, self.__resolve_current_slot())

    def __on_offset_read(self, _requester):
        return (magics.TRANSOP_STATE_OK, [float(self.__offset[0]), float(self.__offset[1])])

    def __on_offset_write(self, _h, _requester, value):
        try:
            self.__offset = [float(value[0]), float(value[1])]
        except (TypeError, ValueError, IndexError):
            return (magics.TRANSOP_STATE_REJ, b"Invalid offset payload.")

        if self.__target_slot >= 0:
            sample_index = self.__stage.slot_to_sample_index(self.__target_slot)
            self.__stage.goto_sample(sample_index, self.__offset)

        return (magics.TRANSOP_STATE_OK, OP_OK)

    def __on_goto_sample_event(self, _s_uuid, param: int, handle: client._EventHandler._IncomingEventHandle):
        slot = int(param)
        if self.__stage.slot_to_sample_index(slot) is None:
            handle.fail(b"Invalid sample slot.")
            return

        self.__op_queue.put(("goto_sample", slot, handle))
        handle.feedback(magics.OP_IN_PROGRESS + f": moving to sample slot {slot}.".encode("utf-8"))

    def __on_goto_event(self, _s_uuid, param, handle: client._EventHandler._IncomingEventHandle):
        try:
            th, z = float(param[0]), float(param[1])
        except (TypeError, ValueError, IndexError):
            handle.fail(b"Invalid goto payload.")
            return

        self.__op_queue.put(("goto", (th, z), handle))
        handle.feedback(magics.OP_IN_PROGRESS + b": moving to requested position.")

    def __on_home_event(self, _s_uuid, _param, handle: client._EventHandler._IncomingEventHandle):
        self.__op_queue.put(("home", None, handle))
        handle.feedback(magics.OP_IN_PROGRESS + b": homing stage.")

    def __on_home_rot_event(self, _s_uuid, _param, handle: client._EventHandler._IncomingEventHandle):
        self.__op_queue.put(("home_rot", None, handle))
        handle.feedback(magics.OP_IN_PROGRESS + b": homing rotation.")

    def __wait_for_slot(self, slot: int, timeout: float = 180.0, handle: client._EventHandler._IncomingEventHandle = None, feedback_msg: str = ""):
        begin = time.monotonic()
        last_feedback = 0.0
        while (time.monotonic() - begin) < timeout:
            cur_slot = self.__resolve_current_slot()
            state = self.__stage.get_state()

            if state == STATE_OFFLINE:
                detail = self.__stage.get_connection_error()
                message = "Sample stage offline"
                if detail:
                    message += f": {detail}"
                raise ConnectionError(message)

            if cur_slot == slot and state == STATE_IDLE:
                return True

            if handle is not None and (time.monotonic() - last_feedback) > 5.0:
                msg = feedback_msg if feedback_msg else f"waiting for sample slot {slot}"
                handle.feedback(magics.OP_IN_PROGRESS + f": {msg}".encode("utf-8"))
                last_feedback = time.monotonic()

            time.sleep(0.1)

        return False

    def __wait_for_idle(self, timeout: float = 180.0, handle: client._EventHandler._IncomingEventHandle = None, feedback_msg: str = ""):
        begin = time.monotonic()
        last_feedback = 0.0
        while (time.monotonic() - begin) < timeout:
            state = self.__stage.get_state()
            if state == STATE_OFFLINE:
                detail = self.__stage.get_connection_error()
                message = "Sample stage offline"
                if detail:
                    message += f": {detail}"
                raise ConnectionError(message)

            if state == STATE_IDLE:
                return True

            if handle is not None and (time.monotonic() - last_feedback) > 5.0:
                msg = feedback_msg if feedback_msg else "waiting for stage idle"
                handle.feedback(magics.OP_IN_PROGRESS + f": {msg}".encode("utf-8"))
                last_feedback = time.monotonic()

            time.sleep(0.1)

        return False

    def __worker_thread(self, stop_flag: daemon.StopFlag):
        while stop_flag.run() and self.__run:
            try:
                op, payload, handle = self.__op_queue.get(timeout=0.1)
            except queue.Empty:
                continue

            try:
                if op == "control_cleanup":
                    if payload:
                        self.__exp_active = False
                        self.__exp_selected_slot = None
                        self.__pending_stop = False
                        for name in ("preinit", "start", "stop"):
                            attribute = "_SampleMotionSubsystem__" + name + "_handle"
                            pending = getattr(self, attribute, None)
                            if pending is not None:
                                pending.fail(b"Sample activity ownership ended.")
                                setattr(self, attribute, None)
                    if not self.__wait_for_idle(timeout=25.0):
                        handle.fail(b"Sample motion has not drained; control remains unavailable.")
                    else:
                        handle.ret()
                    continue
                self.__check_control(handle, begin=op != "exp_preinit")
                if op == "goto_sample":
                    slot = int(payload)
                    sample_index = self.__stage.slot_to_sample_index(slot)
                    self.__target_slot = slot
                    self.__stage.goto_sample(sample_index, self.__offset)

                    if not self.__wait_for_slot(slot, handle=handle, feedback_msg=f"moving to sample slot {slot}"):
                        handle.fail(b"Timed out waiting for target sample.")
                        continue

                    self.__check_control(handle)
                    handle.ret(OP_OK + f": reached sample slot {slot}.".encode("utf-8"))

                elif op == "goto":
                    th, z = payload
                    self.__target_slot = -1
                    self.__stage.move_to(th, z)

                    if not self.__wait_for_idle(handle=handle, feedback_msg="moving to requested position"):
                        handle.fail(b"Timed out waiting for target position.")
                        continue

                    self.__check_control(handle)
                    handle.ret(OP_OK + b": reached requested position.")

                elif op == "offset":
                    requester, value = payload
                    state, result = self.__on_offset_write(None, requester, value)
                    if state != magics.TRANSOP_STATE_OK:
                        handle.fail(result)
                        continue
                    if not self.__wait_for_idle(handle=handle, feedback_msg="applying sample offset"):
                        handle.fail(b"Timed out waiting for sample offset motion.")
                        continue
                    self.__check_control(handle)
                    handle.ret(result)

                elif op == "home":
                    self.__stage.home()
                    if not self.__wait_for_idle(handle=handle, feedback_msg="homing stage"):
                        handle.fail(b"Timed out waiting for home completion.")
                        continue
                    if self.__stage.get_homing_error():
                        handle.fail(self.__stage.get_homing_error().encode("utf-8", errors="replace"))
                        continue
                    self.__stage.clear_homing_error()
                    self.__target_slot = -1
                    self.__check_control(handle)
                    handle.ret(OP_OK + b": home complete.")

                elif op == "home_rot":
                    self.__stage.home_rot()
                    if not self.__wait_for_idle(handle=handle, feedback_msg="homing rotational axis"):
                        handle.fail(b"Timed out waiting for rotational home completion.")
                        continue
                    if self.__stage.get_homing_error():
                        handle.fail(self.__stage.get_homing_error().encode("utf-8", errors="replace"))
                        continue
                    self.__stage.clear_homing_error()
                    self.__target_slot = -1
                    self.__check_control(handle)
                    handle.ret(OP_OK + b": rotational home complete.")

                elif op == "exp_preinit":
                    slot = int(payload)

                    if self.__stage.slot_to_sample_index(slot) is None:
                        self.__fail_preinit(b"Invalid sample slot in experiment settings.")
                        continue

                    if self.__resolve_current_slot() == slot and self.__stage.get_state() == STATE_IDLE:
                        self.__log(f"Preinit skip: already at sample slot {slot}.", level="INFO", event="preinit_skip")
                        self._on_did_preinit(OP_OK + f": already at sample slot {slot}.".encode("utf-8"))
                        self.__preinit_handle = None
                        continue

                    handle.feedback(magics.OP_IN_PROGRESS + b": preinit homing rotational axis.")
                    self.__stage.home_rot()
                    if not self.__wait_for_idle(handle=handle, feedback_msg="preinit homing rotational axis"):
                        self.__fail_preinit(b"Timed out while homing rotational axis.")
                        continue
                    if self.__stage.get_homing_error():
                        self.__fail_preinit(self.__stage.get_homing_error().encode("utf-8", errors="replace"))
                        continue
                    self.__stage.clear_homing_error()

                    self.__check_control(handle)
                    self.__target_slot = slot
                    sample_index = self.__stage.slot_to_sample_index(slot)
                    handle.feedback(magics.OP_IN_PROGRESS + f": preinit moving to sample slot {slot}.".encode("utf-8"))
                    self.__stage.goto_sample(sample_index, self.__offset)
                    if not self.__wait_for_slot(slot, handle=handle, feedback_msg=f"preinit moving to sample slot {slot}"):
                        self.__fail_preinit(b"Timed out while moving to selected sample slot.")
                        continue

                    self.__check_control(handle)
                    self._on_did_preinit(OP_OK + f": sample slot {slot} in position.".encode("utf-8"))
                    self.__preinit_handle = None

            except Exception as exc:
                self.__log(f"Operation failed: {exc}", level="ERROR")
                if op == "exp_preinit":
                    self.__fail_preinit(str(exc).encode("utf-8", errors="replace"))
                else:
                    handle.fail(str(exc).encode("utf-8", errors="replace"))

    def __publisher_thread(self, stop_flag: daemon.StopFlag):
        while stop_flag.run() and self.__run:
            if self.__enabled_publisher is not None:
                self.__enabled_publisher.value = 1 if self.__stage.is_enabled() else 0

            if self.__status_publisher is not None:
                self.__status_publisher.value = int(self.__stage.get_state())

            if self.__position_publisher is not None:
                th, z = self.__stage.get_position()
                self.__position_publisher.value = [float(th), float(z)]

            self.__update_status_items()

            if self.__start_handle is not None:
                self._on_did_start(OP_OK + b": start complete.")
                self.__start_handle = None

            if self.__pending_stop and self.__stop_handle is not None:
                self.__pending_stop = False
                self.__exp_active = False
                self.__exp_selected_slot = None
                self._on_did_stop(OP_OK + b": experiment state cleared.")
                self.__stop_handle = None

            time.sleep(0.1)

    def ok(self):
        return self.__run and self.__client.ok() and self.__daemon.is_ok()

    def close(self):
        self.__run = False

        if self.__daemon is not None:
            self.__daemon.stop()

        if self.__stage is not None:
            self.__stage.close()

        if self.__client is not None:
            self.__client.close()

        if self.__logger_sock is not None:
            self.__logger_sock.close()


def main(stop_event, *, stage_factory=None):
    subsystem = SampleMotionSubsystem(stage_factory=stage_factory)
    print("Sample motion subsystem started.")

    try:
        while subsystem.ok() and not (stop_event is not None and stop_event.is_set()):
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        subsystem.close()

    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Sample motion subsystem")
    _args = parser.parse_args()
    main(None)
