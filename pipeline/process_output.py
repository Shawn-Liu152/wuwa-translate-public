"""Cancelable backpressure for line-oriented subprocess output."""
import queue
import threading


class OutputBuffer(queue.Queue):
    def __init__(self, capacity=256):
        super().__init__(maxsize=capacity)
        self.stopped = threading.Event()

    def offer(self, line):
        while not self.stopped.is_set():
            try:
                self.put(line, timeout=0.1)
                return True
            except queue.Full:
                continue
        return False
