FROM redis:7.4-alpine
COPY deploy/queues/broker.sh /usr/local/bin/broker.sh
ENTRYPOINT ["sh", "/usr/local/bin/broker.sh"]
