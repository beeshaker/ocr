import configparser
import datetime
import sqlite3
import time

class Conn():
    
    def connection(self,inv):
        time.sleep(3)
        max_attempts = 3
        current_attempt = 0
        response_received = False
        # Connect to the database file
        config = configparser.ConfigParser()
        config.read(r'C:\NewAgeOcr\QR\settings.ini')
        server_name = config.get('NETWORK', 'db')
        
       
        conn = sqlite3.connect(r'{server}'.format(server=server_name))
        #conn = sqlite3.connect(r'\\Desktop-pg7pil3\db\FBTransaction.db')

        # Create a cursor object to execute SQL commands
        cursor = conn.cursor()
        while current_attempt < max_attempts and not response_received:

        # Execute SQL commands using the cursor
            cursor.execute("Select Date, MwNum, SerialNumber, QrCode, BuyerPIN from fb_transaction where TsNum ="+ "'"+ inv+"';")
        #cursor.execute("Select Date, MwNum, SerialNumber, QrCode from fb_transaction where TsNum =" +"'INV000011'"+ ";")
            row = cursor.fetchone()
            if row is not None:
        # Response received, no need to rerun
                response_received = True
            else:
                # No response received, wait 5 seconds before retrying
                time.sleep(5)
                current_attempt += 1

        if response_received:
    
            date = row[0]
            cuin = row[1]
            cusn = row[2]
            qrcode = row[3]

            
            datetime_obj = datetime.datetime.strptime(date, '%Y-%m-%d %H:%M:%S')
            new_format = '%d/%m/%Y %H:%M'  # e.g. "24/02/2022 03:30 PM"
            new_datetime_str = datetime_obj.strftime(new_format)
            date = str(new_datetime_str)
            conn.close()
        
        return {'date': date, 'cuin':cuin, 'cusn': cusn,'qrcode':qrcode}
    
    
        
