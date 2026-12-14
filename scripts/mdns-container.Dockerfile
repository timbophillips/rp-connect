FROM alpine:3.22

RUN apk add --no-cache python3 py3-dbus py3-gobject3 iproute2-minimal avahi dbus
# Run private Avahi as the same unprivileged user as the publisher.
RUN sed -i -E 's/^avahi:[^:]*:[0-9]+:[0-9]+:/avahi:x:65534:65534:/' /etc/passwd \
    && sed -i -E 's/^avahi:[^:]*:[0-9]+:/avahi:x:65534:/' /etc/group \
    && grep -q '^avahi:x:65534:65534:' /etc/passwd \
    && grep -q '^avahi:x:65534:' /etc/group \
    && rm -f /etc/avahi/services/ssh.service /etc/avahi/services/sftp-ssh.service
COPY scripts/mdns_aliases.py scripts/mdns_bus_proxy.py scripts/mdns-container.conf /opt/rp-connect/
ENTRYPOINT ["python3", "-u", "-B", "/opt/rp-connect/mdns_bus_proxy.py"]
