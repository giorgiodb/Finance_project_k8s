import yfinance as yf
from circuitBreaker import CircuitBreaker
import time
from datetime import datetime, timedelta
from database import Session, FinancialData, Users
from confluent_kafka import Producer
import json
import prometheus_client
import time
import socket
import os

def getPrice(ticker):
    values = yf.Ticker(ticker).history(period="1d") 
    if values.empty:
        raise ValueError(f"Nessun valore trovato per {ticker}")
    return values

#Metriche
SERVICE_NAME = "data_collector"
NODE_NAME = socket.gethostname()
METRICS_PORT = 9998

DOWNLOAD_TIME = prometheus_client.Gauge(
    "download_time", 
    "Tempo di download delle informazioni", 
    ["service", "hostname"]
)

REQUEST_COUNT = prometheus_client.Counter(
    "request_count", 
    "Numero di richieste ricevute", 
    ["service", "hostname"]
)

producer_config = {
    'bootstrap.servers': os.getenv("BOOTSTRAP_SERVERS", "kafka-service:9092"),
    'acks': 'all',
    'batch.size': 500,
    'linger.ms': 500,
    'delivery.timeout.ms': 30000,
    'max.in.flight.requests.per.connection': 1,
    'retries': 3
}

producer = Producer(producer_config)
topic = 'to-alert-system'

def deliveryReport(err, msg):
    if err:
        print(f"Consegna messaggio fallita: {err}. Dettagli messaggio: {msg}")
    else:
        print(f"Messaggio consegnato al topic {msg.topic()} con partizione [{msg.partition()}] e offset {msg.offset()}")


def dataCollector(session, circuitBreaker):
    error_occurred = False
    timestamp = datetime.now().isoformat()
    message = {'timestamp':timestamp , 'data':'Ciclo di raccolta dati completato'}

    start_time = time.time()
    try:
        users = session.query(Users).all()
        if not users:
            print("Nessun utente trovato nel database.")
        for user in users:
            try:
                tickerPrices = circuitBreaker.call(getPrice, user.ticker)
                
                if 'Close' not in tickerPrices.columns or tickerPrices['Close'].isnull().all():
                    raise ValueError(f"Nessun valore 'Close' valido per il ticker {user.ticker}")
                price = float(tickerPrices['Close'].iloc[0])

                session.add(FinancialData(
                    ticker = user.ticker,
                    value = price
                ))
                session.commit()

                REQUEST_COUNT.labels(service=SERVICE_NAME, hostname=NODE_NAME).inc()

            except Exception as e:
                error_occurred = True
                print(f"Errore durante l'elaborazione del ticker. {e}")
        
    except Exception as e:
        error_occurred = True
        print(f"Errore generale nella funzione dataCollector: {e}")
    finally:
        end_time = time.time()
        elapsed_time = end_time - start_time
        DOWNLOAD_TIME.labels(service=SERVICE_NAME, hostname=NODE_NAME).set(elapsed_time)

        if not error_occurred:
            print("Ciclo di raccolta dati completato, attendo 3 minuti per recuperare il nuovo valore")
            producer.produce(topic, json.dumps(message), callback=deliveryReport)
            producer.flush()
        else:
            print("Ciclo di raccolta dati completato con errori, attendo 3 minuti prima di riprovare")


def cleanData(session):
    ticks = session.query(FinancialData.ticker).distinct().all()
    tickers = [t[0] for t in ticks]

    for ticker in tickers:
        totRecords = session.query(FinancialData).filter_by(ticker=ticker).count()

        if totRecords > 20:
            recordsToDelete = totRecords - 20
            oldRecords = session.query(FinancialData.id).filter_by(ticker=ticker).order_by(FinancialData.timestamp.asc()).limit(recordsToDelete).all()
            oldRecordID = [record.id for record in oldRecords]
            session.query(FinancialData).filter(FinancialData.id.in_(oldRecordID)).delete(synchronize_session=False)
            session.commit()
            print(f"Eliminati {recordsToDelete} vecchi record per il ticker {ticker}")
        else:
            print(f"Nessun record da eliminare per il ticker {ticker}")


def main():
    circuitBreaker = CircuitBreaker(failure_threshold=3, recovery_timeout=60)
    lastCleanTime = datetime.now() 
    cleanInterval = timedelta(hours=12)

    prometheus_client.start_http_server(METRICS_PORT)
    print(f"Exporter per '{SERVICE_NAME}' in esecuzione su http://{NODE_NAME}:{METRICS_PORT}/metrics")

    while True:
        startTime = datetime.now()
        print(f"Inizio raccolta dati alle {startTime.strftime('%H:%M:%S')}")
        with Session() as session:
            dataCollector(session, circuitBreaker)
        
        currentTime = datetime.now()
        lastClean = currentTime - lastCleanTime
        if lastClean >= cleanInterval:
            print(f"Inizio pulizia dei dati alle {currentTime.strftime('%H:%M:%S')}")
            with Session() as session:
                cleanData(session)
            print("Pulizia completata.")
            lastCleanTime = currentTime
        else:
            timeRemaining = cleanInterval - lastClean
            print(f"Prossima pulizia tra {str(timeRemaining).split('.')[0]}")

        time.sleep(60)

if __name__ == "__main__":
    main()
